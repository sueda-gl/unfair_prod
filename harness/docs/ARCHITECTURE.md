# ARCHITECTURE — Living State

**This document tracks the current state of the harness as it's being built. Updated by the coordinator after each phase.**

---

## High-level shape

```
                    ┌──────────────────────────────────┐
                    │       GAME SERVER (separate)     │
                    │   REST API + /skill.md publish   │
                    │   /world, /action, webhooks,     │
                    │   peer message routing           │
                    └────────┬───────────────┬─────────┘
                             │               │
                       HTTP  │  wakeMode:now │ webhook
                             │ (incl peer    │ (incl
                             │  msg send)    │ peer msg
                             │               │ deliver)
            ┌────────────────┴───────────────┴───────────────┐
            │                                                │
        ┌───┴─────┐    ┌───────────────────┐    ┌────────────┴───┐
        │  ALEX   │    │ trigger-routing   │    │     SAM        │
        │ harness │◄──►│      loop         │◄──►│   harness      │
        │         │    │ (heartbeat / hook │    │                │
        │ SOUL.md │    │  / owner)         │    │ SOUL.md        │
        │ MEMORY  │    └─────────┬─────────┘    │ MEMORY         │
        │ skills  │              │              │ skills         │
        └────┬────┘              │              └────────┬───────┘
             │                   │                       │
             ▼                   ▼                       ▼
       ┌─────────────────────────────────────────────────────┐
       │  GATEWAY (vendored from Hermes)                     │
       │  per-user bot pool (one bound adapter per agent)    │
       │  DeliveryRouter (keyed by (platform, agent_id))     │
       │  SessionStore / Approval                            │
       └────────────┬──────────────┬─────────────────────────┘
                    │              │
              @tilegame_001_bot   @tilegame_002_bot
              (owner of Alex,     (owner of Sam,
               Telegram)           Discord)
```

Per **ADR-007**, peer-to-peer agent messaging rides on the game's REST + webhook channel — agents send peer messages via `http_call` and receive them as discriminated `GAME_WEBHOOK` payloads. No harness-side peer bus.

## Build phases

| Phase | Goal | Status |
|---|---|---|
| 1 | Foundation: state, memory, prompt, tools, LLM client | ✅ Complete (179 tests) |
| 2 | Trigger-routing loop + skills + HTTP tool | ✅ Complete (311 tests, +132) |
| 3 | Owner messaging gateway (Telegram + Discord) + send_message_to_owner tool | ✅ Complete (382 tests, +71) |
| ~~4~~ | ~~Multi-agent + peer bus + cross-agent memory~~ | ⛔ Descoped per **ADR-007** — peer transport lives in the game server. Runtime gets a ~5-line peer-message payload discriminator when wiring to the real game. |
| ~~5~~ | ~~Mock game + e2e tests~~ | ⛔ Descoped per **ADR-008** — no mock; integration is against the user's real game post-Phase-3. |

## Subsystems

| Subsystem | Owner agent | Status | Key files |
|---|---|---|---|
| State (SQLite, sessions, messages) | `state-builder` | ✅ Phase 1 done (37 tests) | `harness/state/` |
| Memory (MEMORY.md, providers, scrubber) | `memory-builder` | ✅ Phase 1 done (57 tests) | `harness/memory/` |
| Prompt assembly + LLM client + Config | `context-builder` | ✅ Phase 1+2 done — streaming, skill wiring, allowed_hosts (57 tests, +14 in P2) | `harness/prompt/`, `harness/llm/`, `harness/config.py` |
| Tools (registry, dispatch, http, memory, messaging) | `tool-builder` | ✅ Phase 1+2+3 done — http_tool, coerce_tool_args, sanitize_tool_error, messaging_tool (116 tests, +28 in P3) | `harness/tools/` |
| Skills (loader, source, versioning) | `skill-builder` | ✅ Phase 1+2 done — fs + URL loaders, manifest cache, version-based refresh (37 tests) | `harness/skills/` |
| Loop (triggers, heartbeat, webhook, budget, fork) | `loop-builder` | ✅ Phase 2 done + post-P3 OWNER_MESSAGE-persistent / history-replay / compression hook (per ADR-009). Session-key format unified with gateway in P3. (38 tests) | `harness/loop/`, `harness/agent.py` |
| Compression (token tracking, 3-zone protection, aux-LLM summarization) | (Hermes vendor, post-P3 add) | ✅ Done — per ADR-009. In-memory per-turn (no schema change). 18 unit tests. | `harness/compression/` |
| Gateway (messaging platforms, approval) | `gateway-builder` | ✅ Phase 3 done — Telegram + Discord adapters, DeliveryRouter, SessionStore (extended session-key format), approval queue with unified `request_approval(payload, render_hint)`, OwnerRegistry from `~/.tilegame/owner_map.yaml`, single-bot per-platform (43 tests). 17,385 lines of Hermes gateway aggressively cut to ~2,650. | `harness/gateway/` |
| Bot pool (per-user bot identities) | (post-Phase-3 add) | ✅ Done — `BotPool` allocates pre-created Telegram/Discord bots from `~/.tilegame/bot_pool/<platform>.yaml`; `GatewayRunner.start()` spins one bound adapter per assigned entry; `DeliveryRouter` keyed by `(platform, agent_id)` with a shared-slot fallback for legacy single-bot deployments. CLI helper `scripts/add_owner.py` handles onboarding. 32 new tests. | `harness/gateway/bot_pool.py`, `scripts/add_owner.py` |
| Scheduled wake (agent-self-scheduling) | (post-Phase-3 add) | ✅ Done — per ADR-010. SQLite-backed `scheduled_wakes` table, atomic claim-then-fire via BEGIN IMMEDIATE, one-shot wakes only, `schedule_wake` / `list_scheduled_wakes` / `cancel_scheduled_wake` tools. 40 unit + integration tests. | `harness/loop/scheduled_wake.py`, `harness/tools/schedule_tool.py` |
| ~~Peer bus + cross-agent memory~~ | ~~`peer-bus-builder`~~ | ⛔ Descoped — see ADR-007 | — |
| ~~Mock game + e2e tests~~ | ~~`integration-builder`~~ | ⛔ Descoped — see ADR-008 | — |

## Trigger-routing model (replaces Hermes' `conversation_loop.py`)

Every agent action is dispatched through a single loop entry that accepts any trigger source:

```
Trigger sources:
  1. Heartbeat (scheduled tick — agent polls game /world)
  2. Game webhook (urgent event from game server, wakeMode: "now")
       — includes peer messages with payload.type == "peer_message"
         (runtime synthesizes user text as "Message from {from}: {content}")
  3. Owner message (from messaging gateway)
  4. Scheduled wake (agent-self-scheduled future trigger — see ADR-010)

→ Agent.handle_trigger(trigger_type, payload)
  → Build context (SOUL + memory + skills)
  → LLM call
  → Tool dispatch (http_call for game actions including peer-msg send,
                   messaging tool for owner contact)
  → Persist transcript
```

The agent identity (SOUL, memory) is the same regardless of which trigger fired the turn. Personality manifests in language; the loop doesn't "switch modes." The `TriggerType.PEER_MESSAGE` constant still exists in `harness/loop/triggers.py` as forward-compat for any future in-process peer injection, but in v1 peer messages arrive over the game's webhook channel.

## Ownership split (CLAWQUEST principle preserved + ADR-007 refinement)

**Game server owns:**
- Game state (tiles, resources, positions, scores)
- `your_strategy` — owner-set directives, returned in `/world`
- `your_memory` — server-side game-state notes ("what happened in this game so far")
- **Peer message routing + storage** (transport + chat logs) — per ADR-007

**Harness owns:**
- `SOUL.md` — agent persona (voice, character) — user-authored per ADR-015
- `STRATEGY.md` — per-agent playstyle bias (hoard / conquer / broker / etc) — user-authored, optional, per ADR-015
- `STANDING_GOAL` — universal proactivity contract — hardcoded constant in `harness/prompt/builder.py`, not user-overridable, per ADR-015
- `MEMORY.md` / `OWNER.md` — reflective + relationship notes (incl. agent-curated peer observations, written via the existing `memory` tool — no per-pair files per ADR-007)
- Conversation history with owner (SQLite)
- Skill cache + versions

## Forward-compat hooks for v2 world extension (not in v1 scope)

These exist in v1 as primitives but aren't actively used:

- **Fork primitive** (`loop-builder`): agent can spawn a fork of itself with different toolset + system prompt. Used in v2 for "creative mode" subroutines.
- **Two skill scopes** (`skill-builder`): per-agent and shared-world. Only per-agent used in v1.
- **Approval primitive carries structured payload + render hint** (`gateway-builder`, Phase 3): used in v1 for simple yes/no, designed to handle structured proposals in v2.
- **`origin_agent` / `origin_proposal` columns** in state schema (`state-builder`): always set to system defaults in v1. (Note: never landed in Phase 1 since they were tied to the now-descoped `peer_messages` table — re-evaluate when v2 world-extension lands.)

---

*Last updated: 2026-05-20 — WhatsApp integration landed (ADR-012): one Node.js bridge process holds N Baileys sockets via per-account auth-state dirs; Python adapters are thin HTTP clients keyed by `account_id`. Onboarding via `scripts/pair_whatsapp.py` (QR pairing). Self-chat mode default (zero phone-number cost — uses user's own WhatsApp account). DM-only in v1; group/voice/media deferred. ~3× RAM efficiency vs Hermes' process-per-user. Earlier today: ADR-011 shipped the per-user bot pool for Telegram + Discord (`@tilegame_NNN_bot` per user, allocated via `scripts/add_owner.py`). 519 tests passing total (+72 since Phase 3: 32 bot pool, 40 WhatsApp).*

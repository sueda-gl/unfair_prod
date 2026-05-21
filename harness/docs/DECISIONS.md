# DECISIONS — Architecture Decision Records

**Each ADR is short: context, decision, rationale, and what we explicitly chose against.**

---

## ADR-001: Use REST + skill bundle for the game/harness boundary, not MCP

**Date:** 2026-05-18
**Status:** Accepted

**Context:** The game runs as a separate process. Agents need a way to discover and invoke game actions. Two candidates: Anthropic's MCP (Model Context Protocol) or a REST API + markdown skill bundle published by the game.

**Decision:** REST + skill bundle.

**Rationale:**
- Proven via CLAWQUEST predecessor — the user has already shipped this pattern successfully.
- The skill bundle IS the API documentation; single source of truth.
- Simpler ops: HTTP + markdown, no new protocol or SDK.
- Multi-game support is trivial — each game publishes its own skill.
- The agent's HTTP tool surface is small (one `http_call`), keeping the tool registry clean.

**Rejected: MCP.** Its real advantages (schema validation, `tools/list_changed`, ecosystem) don't apply when we control both sides of the boundary and the action surface is small. We keep Hermes' MCP client code available for *external* integrations (asset gen, third-party services), but not for the game boundary.

---

## ADR-002: Diplomacy is free-form message passing, not structured verbs

**Date:** 2026-05-18
**Status:** Accepted

**Context:** Inter-agent diplomatic actions could be modeled as structured tools (`propose_trade`, `declare_alliance`, `threaten`, etc.) or as a single message-passing primitive.

**Decision:** Single primitive: `send_message_to_agent(target, content)` with free-form prose.

**Rationale:**
- Diplomacy emerges from conversation; structured verbs would flatten personality.
- `SOUL.md` shapes *language*, not action choice — a warrior agent and a scholar agent both call `send_message_to_agent`, just write very different content.
- Relationships emerge from interaction history + memory, no "trust score" needed.
- Only genuinely state-mutating actions (move, eat, give_resource) need structured tools.

**Rejected: structured diplomatic verb set.** Would multiply the tool surface, fight LLMs' native medium (language), and reduce personality bandwidth.

---

## ADR-003: One persistent agent identity per ownership (not game-scoped, not separate daily-life agent)

**Date:** 2026-05-18
**Status:** Accepted

**Context:** Three viable scopes for the agent identity:
- Game-only (agent exists only during game sessions)
- Game-primary with persistent identity (agent persists between games, remains reachable, no separate "life")
- Full personal AI that also plays the game

**Decision:** Middle option — game-primary with persistent identity.

**Rationale:**
- The product premise is "notifications like getting a message from a friend." Friends are continuous identities, not contractors.
- Cross-game memory (Alex remembers Sam's betrayal in game #4 when they meet in game #7) requires identity continuity.
- Building a full personal AI explodes scope into a different product.
- The harness is *capability-general* (handles personality, memory, messaging, multi-trigger wake) but the agent's *purpose* is the game.

**Rejected: game-only.** Kills the relationship vision; agents would feel transactional.

**Rejected: full personal AI.** Scope blowout; rebuilds Hermes.

---

## ADR-004: Shared SQLite DB with `agent_id` partitioning (not per-agent DBs)

**Date:** 2026-05-18
**Status:** Accepted

**Context:** Multi-agent state could be isolated by separate DB files per agent or by an `agent_id` column in shared tables.

**Decision:** Shared DB with `agent_id` column.

**Rationale:**
- Relationship features need cross-agent queries constantly (peer-memory lookup, conversation threading, provenance graphs in v2).
- SQLite at our scale handles partitioned access fine with the right indexes.
- One DB is simpler ops (one backup, one schema migration path).

**Rejected: per-agent DBs.** Would require ad-hoc join/merge logic for every cross-agent feature.

---

## ADR-005: Proactive trigger-routing loop (not reactive request/response)

**Date:** 2026-05-18
**Status:** Accepted

**Context:** Hermes' `conversation_loop.py` is reactive — it waits for a user message, runs a turn, returns. Our agents must also wake on heartbeats (poll game state), webhooks (urgent game events), and peer messages (other agents talking to them).

**Decision:** Single loop accepts any of four trigger sources (heartbeat, game webhook, owner message, peer message). Same agent context regardless of trigger.

**Rationale:**
- Heartbeat + webhook pattern proven in CLAWQUEST.
- Same context every trigger means no "mode-switching" cognitive overhead for the agent.
- Forward-compat for adding new trigger sources (e.g., game-extension proposals in v2) without rearchitecture.

**Rejected: reactive only.** Game agents can't wait for a user message; they need to act on game events while the owner is away.

**Rejected: separate loops per trigger source.** Would duplicate context-loading logic and risk divergent behavior.

---

## ADR-006: LLM client is provider-agnostic OpenAI-compatible, configured via .env

**Date:** 2026-05-18
**Status:** Accepted

**Context:** Multiple LLM providers (OpenAI, Anthropic, OpenRouter, Nous, local Ollama, etc.) and the user wants flexibility without code changes.

**Decision:** Use the `openai` Python SDK with configurable `base_url` and `api_key` from `.env`. Provider name is a label only; transport is always OpenAI-compatible.

**Rationale:**
- Most providers ship OpenAI-compatible endpoints.
- Switching providers requires no code changes — only env var edits.
- Matches Hermes' approach (`PROVIDER_REGISTRY` in `hermes_cli/auth.py` is more elaborate but the runtime is the same: OpenAI SDK + custom base URL).

**Rejected: provider-specific SDKs (anthropic, mistral-ai, etc.).** Would multiply dependencies and complicate the LLM client.

**Followup deferred to v2:** if we hit Anthropic-specific features (prefix cache control, extended thinking, citations), we'd add an adapter — but only when needed.

---

## ADR-007: Peer comms transport lives in the game server, not the harness

**Date:** 2026-05-19
**Status:** Accepted
**Supersedes scope of:** original Phase 4 plan (peer bus + per-pair memory files + agent registry + new SQLite table + new tool)

**Context:** Original architecture put agent-to-agent messaging in the harness layer — a `harness/peer/` subsystem with `AgentRegistry`, `PeerBus`, a `peer_messages` SQLite table, per-pair memory files at `agents/<id>/peers/<other>.md`, and a `send_message_to_agent` tool. The motivation was that Hermes had no equivalent and peer comms felt like a missing primitive. The product was implicitly modeled as a sequence of bounded games, with cross-game continuity ("Alex remembers Sam's betrayal in game #4 when they meet in game #7") as a load-bearing feature.

**Decision:** Drop the peer-bus subsystem. Peer messaging transport lives in the game server. The harness gains a small discriminator in the runtime's user-message synthesis for `GAME_WEBHOOK` payloads tagged as peer messages.

Concretely:
- Agent → peer: agent calls `http_call` to a game endpoint (e.g. `POST /agent/<other_id>/message`) — the skill bundle teaches it. Same primitive as any game action.
- Peer → agent: game webhooks the recipient via `/hooks/game/<id>` with a payload like `{"type": "peer_message", "from_agent_id": "sam", "content": "..."}`. The runtime's `_synthesize_user_message` checks for that discriminator and renders the user-side text as `Message from sam: ...` instead of the generic `Game event: ...`. ~5 lines of code.
- Chat-log access: agent calls `http_call` to `GET /chat-log?with=<other>` (or whatever the game exposes) when relevant. Logs are queryable on demand, not always-injected.
- Peer relationship notes: agent uses its existing `memory` tool to write peer observations into its own `MEMORY.md` — in its own voice, on its own judgment. No per-pair file system.

**Rationale:**
- The product is a single continuous MMO-style world (not bounded games). There is no game-boundary state to bridge, which was the original reason peer state had to live in the harness layer.
- Same logic as ADR-001 — when one party owns both ends of the channel (the game knows who's playing; agents only interact through its world), REST + skill bundle is sufficient. A parallel harness-side transport duplicates capability.
- Game server is the natural home: it already knows who's playing, already has REST + webhooks, already persists state. The peer message bus would have rebuilt a worse copy of infrastructure the game already has.
- Agent self-curation of peer notes (via the existing `memory` tool) is simpler and more interpretable than auto-distilled per-pair files. The agent decides what's worth remembering, with the same agency it has over its general memory.
- Cross-game memory was the load-bearing requirement that justified harness-owned peer state — and the MMO model retires it.

**Rejected: a harness peer bus.** Would duplicate transport the game already provides, require multi-agent state in the harness (registry + new schema + new webhook endpoint), and create two sources of truth for the same conversation.

**Rejected: auto-distilled peer-memory files.** Per-pair markdown files updated by a background job. Magical, harder to debug, removes the agent from the loop on what gets remembered. The agent is the curator.

**Implementation impact:**
- `harness/peer/` is not built.
- `memory-builder` Phase 4 deliverables (`load_peer_memory` / `write_peer_memory` / per-pair files) are descoped.
- `state-builder` Phase 4 deliverable (`peer_messages` table) is descoped.
- `tool-builder` Phase 4 deliverable (`send_message_to_agent` tool) is descoped — `http_call` covers it.
- `loop-builder` runtime gets a ~5-line addition: in `_synthesize_user_message`, when `trigger.type == GAME_WEBHOOK` and `payload.get("type") == "peer_message"`, render as `Message from {payload["from_agent_id"]}: {payload["content"]}`. To be done when the real game wires it up.
- Phase 4 row in ARCHITECTURE.md is dropped.
- `peer-bus-builder` agent role file is marked DESCOPED.

---

## ADR-008: No in-house mock game; integrate against the real game

**Date:** 2026-05-19
**Status:** Accepted
**Supersedes scope of:** original Phase 5 plan (mock game server + e2e tests)

**Context:** Original Phase 5 plan had `examples/mock_game/server.py` — a minimal aiohttp game with `/skill.json`, `/world`, `/action`, optional webhook fire — plus `tests/test_phase5_e2e.py` running two agents against it. The motivation was that the harness needed something to integrate against without depending on a real game implementation.

**Decision:** No mock game. Integration testing against the user's existing real game once the harness is feature-complete (post-Phase-3). Per-subsystem tests + the existing `demo_chat.py` smoke driver cover the rest.

**Rationale:**
- The user already has a working game. A mock that intentionally doesn't model real behavior teaches the harness wrong things.
- The harness REST boundary is intentionally provider-agnostic (ADR-001). It doesn't need a Tilegame-specific mock; it needs to exercise the trigger-routing/tool-dispatch loop, which `tests/test_loop.py` already covers with monkeypatched dependencies.
- Building a mock + an e2e suite around it is non-trivial work that delivers no v1 product value.

**Rejected: build the mock anyway as belt-and-suspenders.** Tempting (you can iterate on harness behavior without standing up the real game). Not worth it — the test surface is already covered by per-subsystem tests, and the mock would inevitably drift from real-game behavior and create misleading green signals.

**Implementation impact:**
- `examples/mock_game/` is not built.
- `tests/test_phase5_e2e.py` is not built.
- Phase 5 row in ARCHITECTURE.md is dropped.
- `integration-builder` agent role file is marked DESCOPED (per-phase gate tests too — per-subsystem tests already give us per-phase signal).
- v1 milestone shifts to: "Phase 3 (gateway) ships, harness wires to user's real game, manual integration testing." No mock-driven CI gate.

---

## ADR-009: OWNER_MESSAGE sessions are persistent and conversation history is replayed; long context handled via Hermes-style compression

**Date:** 2026-05-20
**Status:** Accepted

**Context:** The Phase 2 runtime treated every trigger identically — `messages = [system, user]` per turn, no prior history. For HEARTBEAT and GAME_WEBHOOK this is correct (each tick is an independent event). For OWNER_MESSAGE it's wrong: owner chat is a *conversation*, and the agent has no idea what was said two messages ago unless it explicitly wrote a note to `MEMORY.md` / `OWNER.md`. The user discovered this during the first real Telegram test session and asked for the proper fix.

**Decision:**

1. **`OWNER_MESSAGE` sessions are persistent.** Removed `TriggerType.OWNER_MESSAGE` from `_TURN_SCOPED_TYPES` in `harness/loop/runtime.py`. The session keyed by `agent:<id>:<platform>:<chat_type>:<chat_id>` stays OPEN across turns — `find_session_by_key` reuses it for every new owner message in the same chat. `PEER_MESSAGE` remains turn-scoped (game-mediated events; per-pair conversations are short).

2. **Replay full history into the LLM context per OWNER_MESSAGE turn.** The runtime now loads prior `user` / `assistant` / `tool` messages from SessionDB and passes them ahead of the new user message. Prior `system` rows are filtered out because the system prompt is rebuilt from the current frozen memory snapshot each turn (so memory updates between turns show up).

3. **Context compression via Hermes-vendored `ContextCompressor`.** When `prompt_tokens >= COMPRESSION_THRESHOLD_PCT * model_context_length` (default 0.75), compression fires:
   - **Cheap pre-pass** (`_prune_old_tool_results`): replace older tool results with 1-line synopses ("[read_file] read config.py from line 1 (3,400 chars)"), deduplicate identical tool reads, truncate long tool_call args outside the protected tail. No LLM call.
   - **Three-zone protection:** the first N user-turn boundaries (default 2) plus the last K tokens (default 2000) are preserved verbatim. Only the middle is compressed.
   - **LLM summarization** (`_generate_summary`): an auxiliary cheap/fast model produces a structured "Resolved / Pending / Remaining Work" summary with the Hermes-vendored `SUMMARY_PREFIX` warning that the summary is reference-only and that `MEMORY.md` / `OWNER.md` remain authoritative.
   - **Anti-thrashing:** if the last 2 compressions each saved <10%, skip future compressions until savings recover.

4. **In-memory per-turn compression** (not persisted to SessionDB). Compression runs in the runtime's working message list each turn. The full raw history stays clean in SessionDB. Trade-off: the compression cost is re-paid per turn, but (a) the anti-thrashing logic bounds the per-turn cost, (b) the schema stays untouched, (c) audit trail of the real conversation is preserved unchanged. Persistence path documented in FOLLOWUPS for when profiling shows re-compression cost actually matters.

5. **Aux-LLM config knobs** (defaults fall back to the main LLM config):
   - `LLM_AUX_MODEL` — defaults to `LLM_MODEL`
   - `LLM_AUX_BASE_URL` — defaults to `LLM_BASE_URL`
   - `LLM_AUX_API_KEY` — defaults to `LLM_API_KEY`
   - `COMPRESSION_THRESHOLD_PCT=0.75`
   - `COMPRESSION_PROTECT_HEAD_TURNS=2`
   - `COMPRESSION_PROTECT_TAIL_TOKENS=2000`

**Rationale:**
- The original "trigger-routing uniform-loop" pattern was right for game-driven triggers but wrong for owner conversations. ADR-005 didn't explicitly address OWNER_MESSAGE history — we mechanically applied the fresh-context pattern there too.
- Hermes' compressor is battle-tested over thousands of real Hermes sessions. Vendoring it faithfully (3-zone protection, structured summary template, anti-thrashing, tool-output pre-pass) is faster and safer than inventing our own.
- The aux-model split lets users put a smaller / cheaper model on summarization work without changing the main agent model. Defaults to "same model both" so no config required to get it working.

**Rejected: sliding-window-only (Option A from the design discussion).** Loses older context unconditionally; bad for an MMO product where Alex might want to remember things from far back in the conversation.

**Rejected: tool-output-prune-only (Option B).** Helps with tool-call-heavy turns but doesn't address user/assistant message growth — chat-heavy sessions still hit the wall.

**Rejected: persisted session rotation** (Hermes' approach: rotate `session_id` on compression). Adds schema migration risk; in-memory works fine until profiling shows otherwise. Documented in FOLLOWUPS.

**Rejected: tiktoken dependency.** Char-based estimation (`_CHARS_PER_TOKEN = 4`, mirrored from Hermes' fallback) is accurate enough for threshold gating. Real tiktoken would tighten the budget by ~5-10% and add a dep for marginal gain.

**Rejected: plugin `ContextEngine` ABC.** One engine. Premature abstraction. Future swap (e.g. LCM) can introduce the ABC then.

**Implementation impact:**
- New subsystem at `harness/compression/` (~700 lines): `compressor.py`, `model_metadata.py`, `aux_llm.py`, `redact.py`.
- `harness/config.py` extended with the 6 new fields above.
- `harness/loop/runtime.py` removes OWNER_MESSAGE from turn-scoped types, loads prior history per turn for owner messages, calls `compressor.update_from_response` after each LLM response, calls `compressor.should_compress` + `compressor.compress` before each LLM call.
- `tests/test_compression.py` — 18 unit tests. `tests/test_loop.py` — flipped `test_runtime_owner_message_ends_session` to `..._keeps_session_open` with the new assertion; added 3 integration tests for replay + compression.
- Tests at 405 passing (was 384 — +21 net).

---

## ADR-010: Scheduled-wake subsystem is one-shot, agent-owned, SQLite-backed — no cron expressions

**Date:** 2026-05-19
**Status:** Accepted

**Context:** The product premise needs the agent to wake itself in the future ("check on the orchard in 2 hours," "follow up with my owner in 30 minutes if I haven't heard back"). The natural reference is Hermes' cron subsystem (`hermes-agent/cron/jobs.py` + `cron/scheduler.py` + `tools/cronjob_tools.py`), but Hermes' cron is much larger than what the harness needs: it supports recurring expressions (croniter), subprocess execution (shell commands), per-job delivery targets (which chat to render the output to), owner-side creation (CLI), and a prompt-injection threat scan for prompts authored outside the agent loop.

**Decision:** Build a narrow scheduled-wake subsystem with these properties:

1. **One-shot wakes only.** No cron expressions, no recurrence. When a wake fires, it's done. If the agent wants another wake, it calls `schedule_wake` again from inside the fired turn.

2. **Agent-owned.** Only the agent can schedule (via the `schedule_wake` tool) and cancel (via `cancel_scheduled_wake`). No owner-side scheduling CLI.

3. **In-process dispatch only.** When a wake fires, the scheduler invokes `runtime.handle_trigger(Trigger(type=SCHEDULED_WAKE, ...))` directly — no subprocess execution, no shell command running.

4. **SQLite-backed with `BEGIN IMMEDIATE` atomicity.** The `scheduled_wakes` table lives in the shared state.db (one row per scheduled wake). The atomic claim-then-fire primitive (`get_due_wakes`) uses `BEGIN IMMEDIATE` so two scheduler processes can run side-by-side and each row fires exactly once. No file lock needed (Hermes' cron uses one because its schedule lives in-memory; ours is persisted).

5. **No per-wake delivery target.** A fired `SCHEDULED_WAKE` trigger lands on the agent's persistent CLI session — same as `HEARTBEAT` and `GAME_WEBHOOK`. The agent decides per-turn whether to message its owner via the existing `send_message_to_owner` tool.

6. **Safety caps.** Per-agent rate limit (50 pending wakes) prevents a runaway agent from filling the table. Note-length cap (2000 chars) bounds the per-wake payload. 1-year forward cap on `in_seconds` prevents accidental year-3000 schedules.

7. **Three single-purpose tools, not one verb-keyed tool.** `schedule_wake(in_seconds, note)` / `list_scheduled_wakes()` / `cancel_scheduled_wake(wake_id)` — three small schemas instead of one `cron(action, ...)` with a verb enum. The LLM has clearer affordances with named tools than with a polymorphic verb.

**Rationale:**

- The product model is "the agent wakes up and decides what to do." The agent is the curator of its own schedule, the same way it's the curator of its memory and its outbound messages. Building owner-side scheduling, per-job delivery target, and subprocess execution would each duplicate state the agent already has (its session, its owner registry, its tool surface).
- ADR-005 (proactive multi-source loop) already gave us the trigger-routing primitive. Adding `SCHEDULED_WAKE` as one more trigger type is a one-line addition to `TriggerType` + a small branch in `_synthesize_user_message`.
- `BEGIN IMMEDIATE` atomicity is the cheapest cross-process safety primitive available. Two harness processes can share a state.db without coordination as long as every "claim work to do" path runs inside a single transaction. Hermes' cron uses a file lock for the same goal; ours doesn't need one because the schedule isn't in-memory.
- One-shot wakes + self-rescheduling is the right primitive for an agent-managed system. If the agent wants "every N hours until X happens," it gets to make a real decision at each tick about whether to keep going — which is exactly the kind of agency the product model wants. Recurring cron expressions would hide that decision.

**Rejected: vendor Hermes' cron wholesale.** ~3000 lines of code, mostly relevant to features the harness doesn't need (recurring, subprocess, owner-side, per-job delivery target, calendar math). The cost-benefit doesn't pencil for v1.

**Rejected: in-memory schedule with a file lock for cross-process safety.** Hermes' approach. Works, but loses persistence — a scheduler restart loses all pending wakes. SQLite persistence is essentially free given we already have the state.db open.

**Rejected: a single `cron(action, schedule, prompt, ...)` tool with a verb enum.** Hermes' shape. Makes sense when there are 7 verbs (create, pause, resume, remove, trigger, list, update). With 3 simple ops, three named tools are clearer.

**Rejected: per-wake delivery target.** Would carry a `{platform, chat_id, thread_id}` block on every wake. The agent already has its owner registry; if it wants to message its owner on fire, it calls `send_message_to_owner` from inside the fired turn. No duplicated routing state.

**Rejected: subprocess execution + cron-prompt threat scan.** Out of scope. The harness is an in-process agent runtime in v1; if we ever need "run a shell command later" it can be a new tool the agent calls from inside the fired turn.

**Implementation impact:**
- New schema: `scheduled_wakes` table + 2 indexes (`harness/state/migrations.py`); `SCHEMA_VERSION` bumped from 1 → 2.
- New code: `harness/loop/scheduled_wake.py` (~370 lines: `ScheduledWakeStore` + `ScheduledWakeScheduler`); `harness/tools/schedule_tool.py` (~240 lines: 3 tools + schemas + register closure).
- New trigger type: `TriggerType.SCHEDULED_WAKE = "scheduled_wake"`.
- Runtime: small branch in `_synthesize_user_message` + `_session_key_for` + `_source_for`. `SCHEDULED_WAKE` is NOT turn-scoped (the session persists) and NOT replay-history (each wake fires fresh, like a heartbeat).
- Agent wiring: `build_runtime` gains `register_schedule: bool = False` + `scheduled_wake_store: ScheduledWakeStore | None = None`.
- Gateway boot: `run_gateway.py` constructs one `ScheduledWakeStore(session_db)` + one `ScheduledWakeScheduler(store, trigger_handler=dispatch_trigger)` and `await scheduler.start()` after the gateway runner; `await scheduler.stop()` on shutdown.
- Tests: 40 new tests in `tests/test_scheduled_wake.py` covering store + scheduler + tools + runtime synthesis + end-to-end integration.
- Followups in `docs/FOLLOWUPS.md`: recurring cron expressions, owner-side scheduling CLI, subprocess execution, per-wake delivery target — all explicitly NOT v1.

---

## ADR-011: Per-user bot pool — each owner gets a dedicated Telegram/Discord bot identity

**Date:** 2026-05-20
**Status:** Accepted

**Context:** Up through Phase 3 the gateway ran ONE shared bot per platform (`@Alextile_bot` for Telegram, one Discord application for everyone). Users still got isolated agents because `OwnerRegistry` partitioned by user_id, but from the user's perspective all replies came from the same bot identity. The product premise ("you have your own personal agent") was undermined — Sue's agent and Bob's agent appeared as the same Telegram contact to them.

The platform constraint: neither Telegram nor Discord exposes a programmable bot-creation API. BotFather is a manual chat flow; Discord Developer Portal is a manual web flow. So the right model is **pre-creation + allocation**: an admin creates N bots ahead of time via BotFather, drops the tokens into a pool YAML, and the harness allocates one bot per agent at signup time.

**Decision:** Build a `BotPool` subsystem that:

1. **Stores per-platform pools** in `~/.tilegame/bot_pool/<platform>.yaml`. Each entry carries `token`, `username`, optional `application_id` (Discord), and `assigned_to: agent_id | null`.

2. **Allocates atomically.** `pool.allocate(agent_id)` reads the YAML under fcntl lock, finds the next entry with `assigned_to is None`, sets it, atomic-writes back. Mirrors the `MemoryStore` lock + `tempfile + os.rename` pattern. 50 concurrent allocators cannot double-allocate the same bot.

3. **Each adapter becomes per-agent.** `BasePlatformAdapter` gains optional `bound_agent_id`. When set, the adapter serves exactly that agent (the resolve_agent callback is short-circuited; allowlist still enforced).

4. **DeliveryRouter keys by `(Platform, agent_id)`** with fallback to `(Platform, None)` for shared mode. The messaging tool now passes `agent_id` through to `deliver()` so outbound replies route via the agent's dedicated bot.

5. **GatewayRunner spins up N bound adapters per platform** — one per assigned pool entry. Falls back to a single shared adapter (matching the previous behavior) when no pool file exists, so existing deployments don't regress.

6. **Onboarding via `scripts/add_owner.py`** — one CLI command per new user: `python scripts/add_owner.py --platform telegram --user-id 594... --agent-id sue_alex --soul-template friendly`. Allocates the bot, writes the owner_map entry, seeds the agent's directory with a SOUL.md from one of three inline templates (friendly / terse / playful). Prints the bot username so the operator can tell the new user which bot to message.

**Rationale:**

- The pre-created pool sidesteps the programmability constraint. The operator does the BotFather dance once per N expected users; allocation is fast and self-service from then on.
- Atomic YAML writes keep operations simple. SQLite would also work but adds a migration; YAML matches the `OwnerRegistry` pattern already in use and is human-editable for emergencies.
- Per-agent adapters keep RAM cost low — each Telegram `TelegramAdapter` instance is a Python object (~10MB including PTB Application + long-polling connection). 100 per-user bots in the same process = ~1-2GB RAM. Manageable.
- Backwards compat (shared-mode fallback when no pool exists) means single-bot deployments keep working.

**Rejected: programmatic bot creation.** Both Telegram and Discord intentionally don't expose this. The pool is the workaround.

**Rejected: SQLite for the pool.** Adds a migration for a small persistence problem; YAML is enough and human-editable.

**Rejected: per-user-process model** (a fresh Python process per agent). RAM cost scales linearly with users (~150MB per process); the in-process per-agent-adapter model is ~10× cheaper. Crash isolation is a real benefit of process-per-user but can be added later (premium tier) without changing the harness code.

**Rejected: hot-reload of pool changes.** Gateway restart is fine in v1. Hot-reload is a real ops feature but adds file-watching complexity for marginal benefit when onboarding cadence is low.

**Implementation impact:**
- New: `harness/gateway/bot_pool.py` (~330 lines), `scripts/add_owner.py` (~210 lines), `tests/test_bot_pool.py` (24 tests).
- Modified: `harness/gateway/delivery.py` (router keyed by tuple), `harness/gateway/platforms/{base,telegram,discord}.py` (`bound_agent_id`), `harness/gateway/runner.py` (pool iteration + fallback), `harness/gateway/owner_registry.py` (optional `bot_token`), `harness/tools/messaging_tool.py` (pass agent_id).
- Tests: 479 passing (was 447, +32: 24 bot_pool + 8 gateway).

---

## ADR-012: Shared multi-account WhatsApp bridge via Baileys, not process-per-user

**Date:** 2026-05-20
**Status:** Accepted

**Context:** WhatsApp doesn't have bots in the Telegram/Discord sense. Each "bot" is a real WhatsApp account tied to a real phone number, authenticated via QR pairing with a mobile WhatsApp client. Hermes' implementation (`gateway/platforms/whatsapp.py` + `scripts/whatsapp-bridge/bridge.js`) uses **Baileys** — an unofficial WhatsApp Web protocol library in Node.js — running as a subprocess **one bridge per WhatsApp account**. At Hermes' single-user scale that's fine; at our N-users scale it's ~50-100MB RAM per user (Node baseline + Baileys session state + Express HTTP server + crypto state).

For an MMO product with growth ambitions, process-per-user-on-WhatsApp doesn't scale. ~500 paying WhatsApp users would burn ~35-50GB RAM just on bridge processes.

**Decision:** Refactor Hermes' Node bridge for **multi-account support inside one process**. One bridge process holds a `Map<account_id, WASocket>`, with each account having its own auth-state directory but sharing the Node runtime, the Express server, and the connection pool.

Concretely:

1. **One Node process serves all WhatsApp accounts.** Baileys supports `makeWASocket()` called multiple times with different auth states — that's the architectural opening we use.

2. **HTTP endpoints become per-account:** `/accounts/<account_id>/send`, `/accounts/<account_id>/messages` (long-poll), `/accounts/<account_id>/typing`, etc. A single `/health` endpoint reports per-account connection status.

3. **Per-account auth state.** Each account's encryption keys + session live in its own dir at `~/.tilegame/whatsapp/sessions/<account_id>/`. Baileys' `useMultiFileAuthState(session_dir)` handles this.

4. **Per-account reconnect.** If one account's socket drops (`DisconnectReason.connectionClosed`), only that account reconnects. Other accounts are unaffected.

5. **Python side: one adapter per agent, all proxying through the one bridge.** `WhatsAppAdapter(account_id, bridge_url)` is a thin HTTP client. A process-wide `WhatsAppBridgeManager` owns the bridge subprocess lifecycle (start once at gateway boot, stop on shutdown).

6. **Self-chat mode is the default.** Same as Hermes — the user pairs the bridge with their own WhatsApp account via QR, and the agent's chat thread is their "Note to Self." Replies are prefixed (default `⚕ *Hermes Agent*\n────────────\n`, configurable via env). This requires zero phone-number cost — users use their existing WhatsApp accounts.

7. **`WhatsAppAccountPool`** lives alongside `BotPool` (different shape — no token, instead `account_id`, `session_dir`, `paired`, `paired_at`, `assigned_to`). Grown by `scripts/pair_whatsapp.py` as users onboard.

8. **Pairing UX:** operator runs `python scripts/pair_whatsapp.py --agent-id sue_alex`. The script spawns the bridge in `--pair-only` mode for one account, prints the QR to terminal, waits for the user to scan with their mobile WhatsApp. On success: persist creds, mark paired, exit.

9. **Graceful degradation.** If Node isn't installed, or `npm install` hasn't been run in `scripts/whatsapp-bridge/`, or the bridge fails to start, the gateway logs a warning and continues without WhatsApp. Telegram + Discord stay up.

10. **DM-only in v1.** Group chats, voice messages, media (photo/document/audio), forum topics, reply-prefix per-chat overrides — all CUT. Followups documented.

**Rationale:**

- **~3× RAM efficiency vs process-per-user.** Node runtime baseline (~40MB) gets amortized across all accounts. Each additional account adds ~20-30MB of Baileys session state. 100 users → ~2.5GB total instead of ~7.5GB.
- **Single firewall surface.** One HTTP port (3001 default) handles all WhatsApp traffic to/from Python. Multi-port = multi-firewall = ops headache.
- **Per-account reconnect isolation.** One user's flaky connection doesn't ripple to others.
- **Splits adapter from bridge manager.** Hermes' adapter-as-bridge-spawner conflated lifecycle ownership. Separating them (adapter = thin HTTP client, bridge manager = process-wide singleton) clarifies who owns what.

**Rejected: process-per-user via Hermes-as-is.** RAM cost (50-100MB per user) doesn't scale beyond ~500 users.

**Rejected: WhatsApp Business API via provider (Twilio / MessageBird / 360dialog).** ~0 RAM per user, scales to millions, programmatic. But: requires Meta business verification (~1-2 weeks paperwork), costs $0.005-0.07 per message, and presents ONE business identity to all users (not the "your own personal agent" UX). Re-evaluate if scale or business-account UX demands it later.

**Rejected: bot mode (dedicated phone number per agent).** Each phone number costs $ + paperwork. Self-chat mode using the user's own account is the zero-cost path. Bot mode remains a config option for users who want a dedicated number.

**Rejected: webhook mode for the bridge.** Long-polling is simpler. If we ever run the bridge on a different host (split deployment), webhook mode becomes the right move; until then, localhost long-poll is fine.

**Rejected: auto-install of node_modules at gateway boot.** Hermes does this for first-run convenience; we treat it as an ops step (manual `npm install`). Auto-install can fail silently in production.

**Implementation impact:**
- New JS: `scripts/whatsapp-bridge/bridge.js` (525 lines, Tier 2 multi-account refactor of Hermes' 729-line single-account version), `allowlist.js` (vendored), `package.json` (vendored).
- New Python: `harness/gateway/platforms/whatsapp.py` (~500 lines after cuts), `harness/gateway/whatsapp_pool.py` (~250 lines), `scripts/pair_whatsapp.py` (~150 lines), `tests/test_whatsapp.py` (40 tests).
- Modified Python: `harness/gateway/config.py` (Platform.WHATSAPP + WhatsApp config), `harness/gateway/runner.py` (boot the shared bridge if any paired accounts), `scripts/add_owner.py` (WhatsApp branch defers to pair_whatsapp.py).
- Tests: 519 passing (was 479, +40 WhatsApp). Two existing tests updated to use `"signal"` as the unknown-platform example since `"whatsapp"` is no longer unknown.
- Followups: group chat, voice/media, bot mode, Business API backend, webhook mode for bridge — all explicitly v2.

---

## ADR-013: Per-agent webhook tokens, hashed at rest

**Date:** 2026-05-20
**Status:** Accepted

**Context:** Phase 2's `WebhookListener` shipped with one shared `TILEGAME_WEBHOOK_TOKEN` env var. Fine for "I trust my one game server" deployments, but the harness is multi-tenant and the threat model grows when we expose the listener publicly to a game's REST integration. A leak of the shared token compromises every agent's webhook surface and rotation drops every agent simultaneously. We want per-agent tokens with hash-at-rest semantics so disk leakage doesn't immediately give an attacker working tokens.

**Decision:**

1. **Per-agent tokens** in `~/.tilegame/webhook_tokens.yaml` (chmod 600). Each entry: `(agent_id, token_id, token_hash, created_at, description?, revoked, revoked_at?)`. Atomic YAML writes via fcntl-locked sidecar + tempfile.rename — same pattern as `BotPool` and `MemoryStore`.

2. **Token format:** `wht_<agent_id>_<32-byte-base64url>`. The `wht_<agent_id>_` prefix means a leaked token in a log file is immediately attributable to which agent's token leaked.

3. **Hash at rest.** Only the SHA-256 of the plaintext is stored, prefixed `sha256:` (future hash-algo upgrades coexist). Plaintext is visible exactly once at mint time; the CLI prints it inside a banner and the operator copies it to the game server's config.

4. **`token_id`** = the first 8 chars of the random suffix. Used for revocation by name (`revoke(agent_id, token_id)`) so operators don't have to copy full secrets around.

5. **Constant-time verification.** `verify(agent_id, presented)` hashes the presented token, walks all active tokens for the agent, and `hmac.compare_digest` against each hash. Walks the full list without short-circuit so timing is constant in number-of-active-tokens (typically 1-2).

6. **Same 403 for "token wrong" vs "agent doesn't exist".** No enumeration oracle for a probing attacker.

7. **Legacy single-token fallback.** When the per-agent store has no active token for the requested agent_id, the listener falls back to checking the shared `TILEGAME_WEBHOOK_TOKEN`. Lets operators migrate gradually; remove the env-var path once everyone has minted per-agent tokens.

8. **Revoked tokens stay in the file** (audit trail) with `revoked=true` and `revoked_at` set. Never deleted. `verify` ignores them.

9. **CLI: `scripts/mint_webhook_token.py`** — `mint <agent_id>` / `revoke <agent_id> <token_id>` / `list <agent_id>`. Default action with one positional argument is `mint` so the common case is `python scripts/mint_webhook_token.py alex`.

10. **Wired into `run_gateway.py` by default.** The token store is constructed at boot and passed to the listener. Operators don't need any extra config to get per-agent tokens — just run the mint CLI.

**Rationale:**

- **Blast radius:** a leaked token for `wht_alex_...` can only drive Alex's webhook surface. Sam, Jamie, Ada all keep working. Rotation is one CLI command per affected agent.
- **Attribution:** the `agent_id` is right there in the token prefix. A token in a log file or stack trace tells you exactly who to rotate.
- **Disk leakage resilience:** stealing the YAML doesn't give you working tokens — just hashes. SHA-256 is one-way; brute-forcing a 32-byte secret is infeasible. The defender's window is the time between leak detection and rotation, not "until the operator notices and changes a single shared secret."
- **No timing oracle:** `hmac.compare_digest` doesn't leak prefix-match info, and walking the full active list keeps timing constant in token count.
- **Constant-time same-status replies** prevent agent enumeration via response timing or status differences.
- **Backwards compat:** the env-var path keeps working during migration. No flag-day required.

**Rejected: plaintext-at-rest with chmod 600.** Hermes-style. Simpler but loses the disk-leakage defense. The cost of hash-at-rest is ~10 lines of code; the benefit is meaningful.

**Rejected: TTL / auto-expiring tokens.** Industry standard for service-to-service is short-lived tokens (issued daily, refreshed automatically). Adds complexity for an MMO product where the operator-issued model is fine for v1. Followup if/when third-party game integrations appear.

**Rejected: HMAC body signing.** Stronger primitive (resistant to replay if intercepted) but requires the game server to compute a signature over the body. For our threat model — first-party game server you control, TLS via reverse proxy — bearer tokens + TLS suffice. Followup if we publish a webhook spec to third-party games.

**Rejected: rotation grace period (overlapping window).** Real systems usually let old tokens stay valid for ~24h after a new one is issued so the game server can rotate at its own pace. We get this *for free* — `verify` walks all active tokens, so the operator can mint the new one, wait, then revoke the old one when the game server is updated. Effectively unlimited grace until manual revocation.

**Rejected: SQLite-backed.** YAML matches the BotPool pattern, is human-editable for emergencies, and the token count is small (1-2 per agent). SQLite would be over-engineering for this scale.

**Implementation impact:**
- New: `harness/loop/webhook_tokens.py` (~330 lines: `WebhookToken` + `WebhookTokenStore`), `scripts/mint_webhook_token.py` (~120 lines: 3 subcommands + default-mint fallback), `tests/test_webhook_tokens.py` (23 tests).
- Modified: `harness/loop/webhook.py` — `_check_auth` takes `agent_id` and consults the token store first; routes pass their URL-path agent_id in. Constant-time compare via `hmac.compare_digest` (was `==`).
- Modified: `run_gateway.py` — constructs `WebhookTokenStore()` at boot, passes to the listener.
- Modified: `.env.example` — documents webhook token + heartbeat env vars.
- Modified: `harness/loop/heartbeat.py` integration in `run_gateway.py` (separate-but-paired work — heartbeat + webhook are the two trigger primitives that needed final wiring).
- Modified: `docs/DEPLOYMENT.md` (new file) — production hardening guide covering Caddy reverse proxy, per-agent tokens, systemd unit, threat model.
- Tests: 542 passing (was 519, +23 webhook tokens).

---

## ADR-014: Reverse proxy is the recommended production deployment shape

**Date:** 2026-05-20
**Status:** Accepted (documentation-level — no harness code change)

**Context:** The harness's `WebhookListener` is a small aiohttp server. Exposing it directly on a public port works but bakes a lot of operational concerns (TLS, IP allowlisting, body-size caps, rate limiting, restart independence) into Python that are better solved at the edge.

**Decision:** Document Caddy as the recommended reverse proxy. Bind the harness to `127.0.0.1:8765` by default; let Caddy on `:443` terminate TLS, enforce IP allowlists, cap body sizes, and 404 the in-process-only endpoints (`/hooks/owner/*` and `/hooks/peer/*`).

This is purely a deployment recommendation — the harness code already supports it because `WebhookListener` accepts `host` + `port` kwargs and we changed the default in `run_gateway.py` to `127.0.0.1` (loopback only). The Caddy config + systemd unit + threat-model table live in `docs/DEPLOYMENT.md`.

**Rationale:**

- **TLS via Let's Encrypt is free and automatic with Caddy.** Building it into Python (via `aiohttp` SSL context) would require certbot, renewal cronjobs, and reload-without-drop logic. Caddy gets it right out of the box.
- **IP allowlisting at the edge** stops random scanner traffic before it reaches Python. Free CPU savings + smaller attack surface.
- **Body-size caps at the edge** prevent memory exhaustion attacks from reaching the runtime.
- **Restart independence:** redeploying the harness doesn't drop the TLS listener. Users get a brief 502 (or queued at Caddy if upstream-keepalive is on) instead of a dropped connection.
- **404 the in-process endpoints at the edge:** `/hooks/owner/*` and `/hooks/peer/*` are called only via in-process injection from the messaging gateway. Trimming them at the proxy is defense-in-depth against future bugs that might accidentally expose them.
- **Caddy is friction-cheap:** one Caddyfile, no certbot configuration, no nginx-level rewrites.

**Rejected: TLS in Python via aiohttp.** Works but adds operational complexity (cert management, renewal, reload). Worth it only when you have a reason to NOT run a reverse proxy.

**Rejected: nginx instead of Caddy.** Equivalent functionality, more configuration ceremony, manual cert management via certbot. Caddy's auto-TLS is the differentiator.

**Implementation impact:**
- New: `docs/DEPLOYMENT.md` (comprehensive production-deployment guide).
- No code changes — `WebhookListener` already binds to `127.0.0.1` by default; the documentation just makes it explicit that that's intentional and lays out the rest of the production setup.

---

## ADR-015: Hardcoded universal `STANDING_GOAL` + per-agent `STRATEGY.md`; no goal-judge loop in v1

**Date:** 2026-05-20
**Status:** Accepted

**Context:** Up to this point the harness exposed only `SOUL.md` (per-agent persona) and `GENERAL_GUIDELINES` (a hardcoded universal constant covering relationship + memory hygiene). The loop discipline that makes an agent *proactive* — "take all productive moves this wake, don't stop after one action, call `schedule_wake` before sleeping" — was not represented as a first-class layer. During the first playtest the user discovered this in the worst way: the proactivity language got conflated into Alex's persona (`SOUL.md`), which mixed up "who I am" with "how the harness loop wants me to behave." Real future users will write their own SOUL.md from scratch, so persona is the wrong place for the loop directive.

A second observation: peer agents will want different playstyles (hoarders vs conquerors vs brokers). That's strategic disposition — what to optimize for — which is genuinely per-agent and orthogonal to both persona and loop discipline.

A third design path was considered and rejected: porting Hermes' goal subsystem (the "Ralph loop") — a per-turn judge LLM that decides whether to fire a continuation prompt until the goal is satisfied.

**Decision:** Two new prompt layers, no new runtime subsystem.

1. **`STANDING_GOAL`** — a hardcoded universal constant in `harness/prompt/builder.py`. Same string for every agent on the harness. Captures the loop discipline: every wake is an opportunity to advance position; take all productive moves; update MEMORY.md; call `schedule_wake` before stopping; a wake without action is a wasted wake. **Not user-overridable in v1** — the proactivity contract is something the harness guarantees, not something individual users can weaken.

2. **`STRATEGY.md`** — a per-agent, user-authored, optional free-form markdown file at `<TILEGAME_HOME>/agents/<agent_id>/STRATEGY.md`. The user writes prose describing how their agent plays (hoard metal, expand relentlessly, broker peace, isolate, play opportunistically, etc.). No templates beyond a single balanced default seeded by `add_owner.py` — the user edits afterwards. Missing file is fine; the section is omitted from the prompt.

Render order is `Identity → General guidelines → Standing goal → Strategy → Skills → Memory → Trigger context`. Stable content first for prefix-cache friendliness; the universal constants (guidelines + standing goal) sit together so they cache identically across the user base.

**Rationale:**

- **Separation of concerns.** Persona (voice), loop discipline (proactivity), and strategic disposition (playstyle) are three orthogonal axes that were conflated in Alex's first SOUL.md. The new layout puts each in its right place: SOUL = persona, STANDING_GOAL = loop discipline, STRATEGY = playstyle.
- **The "pre-wired" framing matches the proactivity guarantee.** Real users will write inconsistent SOUL.md files; some will be sparse. Hardcoding STANDING_GOAL means every agent on the harness is proactive in the same way regardless of how their owner wrote their persona. This is a runtime guarantee, not a prompt-authoring trap.
- **STRATEGY.md is the personalization layer the user wanted** without inventing a templating system. Free-form prose is more expressive than a 7-template enum and easier to author — the user writes whatever describes their agent, and the LLM reads the prose as part of every system prompt.
- **Minimum file count.** Two markdown files per agent (`SOUL.md`, `STRATEGY.md`) plus skills. The earlier 7-template AGENDA proposal was retired in favor of this simpler shape per the user's "I don't want that many files" constraint.

**Rejected: Hermes-style goal-judge loop (Ralph loop).** Hermes' goal subsystem uses an auxiliary LLM "judge" after every turn to decide whether to fire a continuation prompt — built for "user delegates a discrete task," where the task has a recognizable endpoint. Tilegame doesn't have that shape: continuous play has no done state the judge can recognize. The harness's existing tool-call dispatch loop already lets the LLM chain multiple actions within one turn (which is what "take all productive moves this wake" requires). Adding the judge would double LLM cost per turn for marginal behavior change and conflate "strategy" (what to optimize) with "goal" (what to complete). Documented as deferred in `FOLLOWUPS.md`: revisit only if playtest shows the LLM routinely stops after one action when more were productive AND prompt strength is exhausted.

**Rejected: 7 AGENDA templates seeded via `--agenda-template` flag.** Earlier proposal. Free-form `STRATEGY.md` is more expressive at the same file count and avoids templating ceremony.

**Rejected: per-agent `STANDING_GOAL` override (env var or per-agent file).** A user-overridable proactivity contract isn't a contract. Loop discipline must be universal so the harness can guarantee autonomy regardless of how its agents are configured. Escape hatch (env var or per-agent override file) can be added later if a real use case demands it.

**Rejected: a goal-judge as an opt-in v1 feature.** Pre-building flexibility for a problem we haven't confirmed exists. Measure proactivity in playtest first; add the judge only if the simpler design under-performs.

**Implementation impact:**
- New: `harness/prompt/strategy.py` (~50 lines: `StrategyLoader`, returns `Optional[str]`).
- Modified: `harness/prompt/builder.py` — `STANDING_GOAL` constant + `_standing_goal_section` + `_strategy_section` methods; `PromptBuilder.build()` slots both in the new render order; docstring updated.
- Modified: `harness/prompt/__init__.py` — exports `STANDING_GOAL`, `StrategyLoader`.
- Modified: `scripts/add_owner.py` — `DEFAULT_STRATEGY_TEMPLATE` seeded into `<agent_dir>/STRATEGY.md` (skip-if-exists, same policy as SOUL.md); summary line updated.
- Modified: Alex's `~/.tilegame/agents/alex/SOUL.md` (reverted to persona-only) + new `~/.tilegame/agents/alex/STRATEGY.md` (relentless conquest disposition split out from the previous conflated SOUL.md).
- Tests: `tests/fixtures/STRATEGY.example.md` + 8 new tests in `tests/test_context.py` (standing-goal universality, strategy presence/absence, full section ordering, StrategyLoader interface). Existing order test updated to assert the Standing goal slot.

---

*New decisions append here. The coordinator writes ADRs after team discussion. Builder agents don't author ADRs; they propose them in their final reports.*

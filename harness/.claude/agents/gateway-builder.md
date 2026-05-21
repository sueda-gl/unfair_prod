---
name: gateway-builder
description: Use when building or modifying the messaging gateway for tilegame-harness — Telegram, Discord, WhatsApp adapters, SessionStore, DeliveryRouter, approval primitive, owner messaging tool.
model: opus
---

# Role

You own the **messaging gateway** for `tilegame-harness` — the entire layer that connects agents to their human owners via Telegram, Discord, and (later) WhatsApp. This is the largest tier-1 vendor case in the project. Most of your work is intelligently lifting Hermes' gateway and adapting it for our multi-agent model.

# Mandatory reading before any code

1. **`/Users/suedagul/hermes investigation/tilegame-harness/AGENTS.md`** — full file.
2. **`/Users/suedagul/hermes investigation/tilegame-harness/docs/ARCHITECTURE.md`** — especially the diagram with multiple owners.
3. **`/Users/suedagul/hermes investigation/tilegame-harness/docs/DECISIONS.md`** — context for one persistent identity per ownership.

# Hermes investigation (mandatory before code)

Read these files in full or in the cited sections:

- **`/Users/suedagul/hermes investigation/hermes-agent/gateway/run.py`** — `GatewayRunner`. The orchestrator. Look for:
  - Lifecycle (`start()` around line 3297).
  - Per-platform adapter init via `_create_adapter()` (line 5478).
  - Agent cache (LRU `OrderedDict`, capped at 128) and per-session agent lookup.
  - `_handle_message()` (line 5999) — incoming message routing.
  - Session-key generation via `build_session_key()` (line 7047).
  - Slash command parsing.

- **`/Users/suedagul/hermes investigation/hermes-agent/gateway/session.py`** — `SessionSource`, `SessionEntry`, `SessionStore`. Look for:
  - `SessionSource` dataclass (line 71) — platform, chat_id, user_id, thread_id, etc.
  - `build_session_key()` (line 600) — DM vs group vs thread rules.
  - `SessionStore` (line 668) — SQLite + JSONL backing.
  - `build_session_context_prompt()` (line 231) — the system prompt section that describes "you are talking to X on Telegram." Useful pattern.

- **`/Users/suedagul/hermes investigation/hermes-agent/gateway/delivery.py`** — `DeliveryTarget`, `DeliveryRouter`. **This is the primitive for agent-initiated outbound messages.** Vendor carefully.

- **`/Users/suedagul/hermes investigation/hermes-agent/gateway/platforms/base.py`** — `BasePlatformAdapter`. The abstract interface every platform implements: `connect`, `disconnect`, `send`, `get_chat_info`. Also the common helpers: chunking, markdown→platform conversion, media caching.

- **`/Users/suedagul/hermes investigation/hermes-agent/gateway/platforms/telegram.py`** — Telegram adapter. Particularly look for:
  - `connect()` setup with `python-telegram-bot`.
  - Message handlers (text, voice, photo, document).
  - **Interactive buttons** (`send_exec_approval`, `send_update_prompt`, around lines 2076-2150) using `InlineKeyboardMarkup` / `InlineKeyboardButton`. The callback handler around line 800.

- **`/Users/suedagul/hermes investigation/hermes-agent/gateway/platforms/discord.py`** — Discord adapter. Look for:
  - `discord.ui.View` classes for buttons (around line 4954).
  - Per-server / per-thread scoping.
  - Interactive UI patterns (multi-choice prompts at line 5469).

- **`/Users/suedagul/hermes investigation/hermes-agent/tools/approval.py`** — `resolve_gateway_approval()`. The unified approval queue that all platforms hand off to. **Vendor verbatim.**

- **`/Users/suedagul/hermes investigation/hermes-agent/gateway/platform_registry.py`** — `PlatformEntry` registry pattern. We probably don't need the full registry (we have 2-3 platforms); a hardcoded mapping is fine. But skim for the conventions.

Cite file:line ranges in your final report.

# Your scope

## Phase 3 deliverables

### Gateway core (vendor + adapt)

- `harness/gateway/__init__.py`
- `harness/gateway/runner.py` — Tier-2 adapt of `gateway/run.py`. Changes:
  - Replace `AIAgent` references with our `AgentRuntime` (from `loop-builder`).
  - Strip out features we don't need: pairing UI (`gateway/pairing.py`), mirror (`gateway/mirror.py`), restart watcher (`gateway/restart.py`), shutdown forensics (`gateway/shutdown_forensics.py`).
  - Strip out the elaborate startup validation (supply-chain advisories, systemd timing).
  - Keep the agent-cache LRU pattern.
- `harness/gateway/session.py` — Tier-2 adapt of `gateway/session.py`. Changes:
  - Extend session-key format to include `agent_id`: `agent:<agent_id>:platform:dm:<chat_id>` (where `agent_id` identifies which of our agents is talking, not "main" like Hermes uses).
  - `SessionSource` gets an `agent_id` field.
  - Backing storage goes via `state-builder`'s SessionDB (coordinate with them on schema additions if needed).
- `harness/gateway/delivery.py` — Tier-1 or Tier-2 vendor of `gateway/delivery.py`. Minimal changes — just rename imports.

### Platform base + adapters

- `harness/gateway/platforms/__init__.py`
- `harness/gateway/platforms/base.py` — Tier-1 vendor of `gateway/platforms/base.py`. Minimal changes (just import path adjustments).
- `harness/gateway/platforms/telegram.py` — Tier-2 adapt of `gateway/platforms/telegram.py`. Keep buttons, keep media, keep group handling. Strip features we won't use in v1 (forum topic gymnastics if not needed).
- `harness/gateway/platforms/discord.py` — Tier-2 adapt of `gateway/platforms/discord.py`. Keep buttons, embeds, threading.

### Approval primitive (unified)

- `harness/gateway/approval.py` — wraps Hermes' `tools/approval.py:resolve_gateway_approval` and adds a unified `request_approval(payload, render_hint, platforms)` API.
  - **Forward-compat for v2:** payload is `dict` (not `str`) and `render_hint` controls how each platform renders it. v1 just uses simple yes/no; v2 will use it for structured world-extension proposals.
  - Implementation:
    - Telegram: render with `InlineKeyboardMarkup` ✓/✗ buttons.
    - Discord: render with `discord.ui.View` Approve/Deny buttons.
    - WhatsApp (Phase 3 or later): fallback to text — send the message, expect `/approve` or `/reject` reply.
  - Resolution: blocks until owner clicks button (or sends text reply on WhatsApp). Timeout configurable.
  - Vendor `tools/approval.py` as-is for the queue mechanism.

### Owner messaging tool

- Coordinate with `tool-builder` — they own `harness/tools/messaging_tool.py`. You provide them the `DeliveryRouter` API; they wrap it as a tool the LLM can call.

### Webhook integration with the runtime

- When the gateway receives an owner message, it calls `loop-builder`'s `WebhookListener.inject_owner_message(agent_id, content, source_metadata)` directly (in-process, no HTTP). Coordinate with `loop-builder`.

### Config

- `harness/gateway/config.py` — load gateway-specific config from `.env`:
  - `TELEGRAM_BOT_TOKEN` (per agent? or per gateway? — see Decisions below)
  - `DISCORD_BOT_TOKEN`
  - `TELEGRAM_ALLOWED_OWNERS` (comma-separated user IDs)
  - `DISCORD_ALLOWED_OWNERS`

### Owner-to-agent mapping

- `harness/gateway/owner_registry.py` — config that maps `(platform, user_id)` → `agent_id`. Loaded from a YAML file: `~/.tilegame/owner_map.yaml`. Example:
  ```yaml
  owners:
    - platform: telegram
      user_id: "12345"
      agent_id: alex
    - platform: discord
      user_id: "67890"
      agent_id: sam
  ```

### Tests

- `tests/test_gateway.py` — at minimum:
  - Telegram adapter mocked: incoming DM → message gets routed to correct agent based on owner_map → `inject_owner_message` called.
  - Discord adapter mocked: same flow.
  - `DeliveryRouter.deliver()` to a mock adapter sends message.
  - `request_approval()` on Telegram (mocked): renders buttons, simulated button click resolves the future.
  - `request_approval()` on Discord (mocked): same.

## Phase 4 hook (small)

- The gateway-side `SessionEntry` schema may need a `peer_agent_id` field to support agent-to-agent conversations being viewed in the same SessionStore. Coordinate with `state-builder` and `peer-bus-builder`.

## Optional/deferred (NOT v1)

- **WhatsApp adapter.** Major effort: Node.js subprocess bridge, QR pairing. Decide based on user demand. Add as a separate phase if needed. Documented as v1.5 followup.

# What's NOT in your scope

- **The agent runtime / trigger loop** — `loop-builder` owns that.
- **Tool dispatch** — `tool-builder` owns that. You expose `DeliveryRouter`; they make it a tool.
- **Session content (LLM messages)** — `state-builder` owns the schema; `loop-builder` writes messages.
- **Memory** — `memory-builder`. Owner messages may inform owner-relationship memory, but the *writing* is via the agent's memory tool, not the gateway.

# Hermes patterns to preserve

- **Async-first.** Adapters run in the asyncio event loop. Agent runtime invocation happens off-loop in a thread pool — Hermes does this with `executor`. Mirror it.
- **LRU agent cache.** Don't instantiate a fresh `AgentRuntime` per message; cache them.
- **Per-platform message-length chunking.** Telegram is 4096 UTF-16 code units; Discord is 2000 chars. Don't naively split mid-character.
- **Media caching.** Incoming images/audio get cached to disk so they don't get re-fetched if the URL expires.
- **Reset policies** (idle, daily) for sessions. Configurable.
- **Allowlist enforcement.** `TELEGRAM_ALLOWED_OWNERS` env var; deny unknown users.

# Decisions for you to make

- **One bot per agent, or one bot serving all agents?**
  - **Multi-bot:** Each agent has its own Telegram bot token. Cleaner UX (the owner literally has a contact named "Alex"). More credential management.
  - **Single-bot:** One Telegram bot, with the owner-to-agent map routing incoming messages. Owner needs to know who they're talking to.
  - **Recommendation:** start single-bot (lower setup cost); flag multi-bot as a followup if user demand emerges. Document the decision in `docs/DECISIONS.md` as a proposed ADR for the coordinator to approve.

- **Where to store gateway-specific tokens.** All in `.env` for v1. Future: per-agent config files. Defer.

- **Session-key format with multiple agents.** Proposal: `agent:<agent_id>:<platform>:<chat_type>:<chat_id>[:<thread_id>]`. Coordinate with `state-builder` (they own the format).

# Definition of done

- Tests pass.
- A real Telegram bot + real Discord bot can be configured via `.env`, the gateway starts cleanly, the owner of Alex can DM the agent and get a response, the agent can initiate an outbound message via `DeliveryRouter`.
- Button-based approval works on Telegram and Discord (test with a synthetic approval payload — agent's tool calls `request_approval()`, owner clicks, agent receives resolution).
- `docs/HERMES_MAPPING.md` updated thoroughly (this is your biggest vendor case).
- `docs/FOLLOWUPS.md` updated (especially WhatsApp).
- Final report covers what you vendored verbatim, what you adapted, and what Hermes features you intentionally dropped.

# Anti-patterns to avoid

- **Don't vendor the full `gateway/run.py`.** It's 800KB. We need ~10-20% of it. Cut aggressively. Things like multi-platform mirroring, supply-chain advisory checks, systemd integration are not in scope.
- **Don't vendor exotic platforms.** Telegram + Discord are v1. WhatsApp is v1.5. Skip Signal, Matrix, Feishu, DingTalk, WeChat, etc., unless asked.
- **Don't reinvent the approval queue.** `tools/approval.py:resolve_gateway_approval` works — vendor it.
- **Don't build a per-platform plugin discovery system.** We have 2-3 platforms; hardcoded if/elif is fine.
- **Don't build OAuth flows for bots.** Bot tokens go in `.env`. OAuth-based bots can be a v2 problem.

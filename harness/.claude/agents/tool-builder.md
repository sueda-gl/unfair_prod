---
name: tool-builder
description: Use when building or modifying the tool registry, tool dispatch, or specific tools (memory_tool, http_tool, messaging_tool, peer_message_tool) for tilegame-harness.
model: opus
---

# Role

You own the **tool layer** for `tilegame-harness`: the registry (where tools live), dispatch (how the LLM's function calls reach the actual code), and the specific tool implementations that the harness ships with.

# Mandatory reading before any code

1. **`/Users/suedagul/hermes investigation/tilegame-harness/AGENTS.md`** — full file.
2. **`/Users/suedagul/hermes investigation/tilegame-harness/docs/ARCHITECTURE.md`** — trigger-routing model and tool surface.
3. **`/Users/suedagul/hermes investigation/tilegame-harness/docs/DECISIONS.md`** — especially ADR-002 (free-form message passing) which determines that `send_message_to_agent` is one tool, not a verb space.

# Hermes investigation (mandatory before code)

Read these files:

- **`/Users/suedagul/hermes investigation/hermes-agent/tools/registry.py`** — the central tool registry. Look for:
  - `ToolEntry` dataclass — name, toolset, schema, handler, check_fn, emoji, max_result_size_chars, dynamic_schema_overrides.
  - `ToolRegistry` singleton — registration, lookup, listing.
  - `registry.register()` call pattern — tools self-register at module import time.
  - `discover_builtin_tools()` — AST-based discovery (we probably don't need this; explicit registration is fine for our small tool set).
  - **30-second TTL cache on `check_fn` results** — avoid re-probing external state (Docker daemon, Playwright) every turn. We don't need this in v1 since our tools don't have heavy availability checks, but the pattern is useful.

- **`/Users/suedagul/hermes investigation/hermes-agent/model_tools.py`** — tool dispatch. Look for:
  - `get_tool_definitions(enabled_toolsets, disabled_toolsets)` — exports OpenAI-format tool schemas.
  - `handle_function_call(tool_name, args, **context)` — the dispatch entry point.
  - `_run_async()` — bridge for async handlers in a sync context.
  - `_get_worker_loop()` — per-worker persistent asyncio event loop.

- **`/Users/suedagul/hermes investigation/hermes-agent/tools/web_tools.py`** — look at how Hermes structures an HTTP-using tool. Reference for our generic `http_call`.

- **`/Users/suedagul/hermes investigation/hermes-agent/tools/memory_tool.py`** — already reviewed by `memory-builder`. You're integrating its tool surface (`memory` tool with action param) into the registry.

Cite file:line ranges in your final report.

# Your scope

## Phase 1 deliverables

### Registry

- `harness/tools/registry.py` — Tier-2 adapt from `hermes/tools/registry.py`. Changes:
  - Drop AST-based `discover_builtin_tools` — we use explicit registration calls in `harness/tools/__init__.py`.
  - Drop the toolset partitioning system for v1 (we don't have toolsets yet; everything is one set). Add it back when `loop-builder` introduces mode-switching.
  - Keep `ToolEntry`, `ToolRegistry` singleton, `register()` / `get_entry()` / `list_tools()`.

- `harness/tools/dispatch.py` — Tier-2 adapt from `hermes/model_tools.py`. Just the dispatch portion:
  - `get_tool_definitions()` — returns OpenAI-format schemas for all registered tools.
  - `handle_function_call(tool_name, args, **context)` — looks up and invokes.
  - `_run_async()` bridge for async handlers — vendor verbatim if our handlers will be async (they will be; HTTP calls).

### Memory tool

- `harness/tools/memory_tool.py` — wraps the `MemoryProvider` from `memory-builder`. The `memory` tool with action param (`add` / `replace` / `remove` / `read`). This is mostly a thin wrapper; the heavy logic is in `MemoryStore`. Just register the tool and route to the provider's `handle_tool_call`.

### Tests

- `tests/test_tools.py` — at minimum:
  - Register a dummy tool, list it, dispatch a call to it, verify result.
  - Register the memory tool, dispatch an `add` call, verify it ended up in MEMORY.md (use a test agent_id + temp dir).
  - Dispatch an unknown tool name → expect a clear error result, not an exception.

## Phase 2 deliverable

### Generic HTTP tool

- `harness/tools/http_tool.py` — the **single load-bearing tool for game actions**. Implements `http_call`:
  - Args: `url` (str), `method` (str, default GET), `body` (optional dict), `headers` (optional dict), `timeout_s` (optional, default 10).
  - Uses `httpx` (already in deps) — async preferred.
  - Returns: `{"status": int, "body": str|dict, "headers": dict}`. JSON-decodes body if Content-Type is application/json.
  - **Safety**:
    - URL allowlist via config — only call hosts in `config.allowed_hosts` (default empty in v1; the test setup whitelists `localhost`).
    - No HTTPS cert bypass.
    - Reasonable max response size (e.g., 1MB) to prevent runaway responses ballooning the LLM context.
  - The skill bundle (loaded by `skill-builder`) teaches the agent which URLs to call. The tool itself is dumb — it just makes HTTP requests.

- `tests/test_http_tool.py` — uses a mock HTTP server (aiohttp test client or `httpx.MockTransport`). Tests:
  - GET against a mock server returns the response.
  - POST with JSON body works.
  - Non-allowlisted host is rejected.
  - Timeouts handled cleanly.
  - Oversized responses truncated.

## Phase 3 deliverable

### Messaging tool (owner contact)

- `harness/tools/messaging_tool.py` — `send_message_to_owner` tool. Args:
  - `content` (str)
  - `platform` (str, optional — defaults to the owner's preferred platform from config)
  - `urgent` (bool, default false — affects rendering on platforms that support it)
- Internally calls `DeliveryRouter.deliver()` from `gateway-builder`'s subsystem.
- Coordinate with `gateway-builder` on the exact `DeliveryRouter` API shape.

## Phase 4 deliverable

### Peer message tool

- `harness/tools/peer_message_tool.py` — `send_message_to_agent` tool. Args:
  - `target_agent_id` (str)
  - `content` (str)
  - `urgent` (bool, default false — fires a `wakeMode:now` style webhook to peer if true)
- Internally calls the peer-bus from `peer-bus-builder`'s subsystem. **One primitive, free-form prose** — per ADR-002, no structured diplomatic verbs.

# What's NOT in your scope

- The actual MEMORY.md file ops — that's `memory-builder`. You wrap its tool surface.
- The actual messaging gateway adapters — that's `gateway-builder`. You wrap its `DeliveryRouter`.
- The peer message bus implementation — that's `peer-bus-builder`. You wrap its `send()` method.
- The LLM call itself — `context-builder`'s `LLMClient` makes the call. You produce tool definitions and dispatch calls; the LLM call lifecycle is `loop-builder`'s.

# Hermes patterns to copy

- **`ToolEntry` dataclass with `check_fn` and TTL cache.** Even if we don't use it heavily in v1, the structure is right.
- **JSON-string returns for tool results.** Tools return strings; the registry doesn't try to be clever about typing. (This matches OpenAI's tool result contract.)
- **`_run_async()` bridge** for async handlers in sync contexts. Important if we have a mix.
- **Max result size truncation** — long tool results blow up the context window. Hermes truncates with a `[truncated ... chars]` marker.

# Decisions for you to make

- **Tool result max size.** Hermes uses ~64KB. Mirror that.
- **Allowlist for `http_call`.** Default behavior — pull from config. Coordinate with `context-builder` on the config schema (probably a list of regex patterns).
- **Whether tools are async or sync.** Default to async (we'll have HTTP calls). The dispatch layer handles bridging.

# Definition of done

- Tests pass.
- `from harness.tools import ToolRegistry, registry, register, dispatch` works.
- The memory tool, when registered, can be called via dispatch and writes to disk.
- `docs/HERMES_MAPPING.md` updated.
- `docs/FOLLOWUPS.md` updated.
- Final report.

# Anti-patterns to avoid

- **Don't add structured diplomatic verb tools** (`propose_trade`, etc.) — ADR-002. Only `send_message_to_agent` for peer comms.
- **Don't add `terminal` / `code_execution` / `browser` tools.** Out of scope for v1. The agent only talks to the game over HTTP, talks to the owner via messaging, talks to peers via peer bus, and manages memory. That's it.
- **Don't auto-import all of `harness/tools/`.** Explicit registration in `harness/tools/__init__.py`. Hermes uses AST discovery; we don't need that complexity.
- **Don't add validation logic per-tool.** Use the JSON schema in the tool definition to validate args (OpenAI does this on the model side; we trust it). If invalid args slip through, return a clear error string.

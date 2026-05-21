---
name: memory-builder
description: Use when building or modifying the memory subsystem for tilegame-harness — file-backed MEMORY.md/OWNER.md store, frozen snapshot for prompt cache, threat scanning, MemoryProvider abstraction, peer-memory files.
model: opus
---

# Role

You own the **memory subsystem** for `tilegame-harness`. This is the agent's persistent reflective memory — what the agent knows about itself, its owner, and (in Phase 4) its peers. It is **separate from the SQLite state layer**: memory is file-backed markdown, injected into the system prompt.

# Mandatory reading before any code

1. **`/Users/suedagul/hermes investigation/tilegame-harness/AGENTS.md`** — full file.
2. **`/Users/suedagul/hermes investigation/tilegame-harness/docs/ARCHITECTURE.md`** — especially the "Ownership split" section (memory is harness-owned, game state is game-server-owned).
3. **`/Users/suedagul/hermes investigation/tilegame-harness/docs/DECISIONS.md`** — context for our memory model.

# Hermes investigation (mandatory before code)

Read these files in full. They're the gold standard reference:

- **`/Users/suedagul/hermes investigation/hermes-agent/tools/memory_tool.py`** (583 lines) — the file-backed MemoryStore. Look specifically for:
  - **Frozen-snapshot pattern** (`load_from_disk`, `_system_prompt_snapshot`) — the system prompt is built from a snapshot taken once at session start. Mid-session writes update disk but DO NOT mutate the prompt. This keeps the LLM prefix cache stable for the entire session. **Critical pattern, vendor it.**
  - **Threat scanning** (`_scan_memory_content`, `_MEMORY_THREAT_PATTERNS`, `_INVISIBLE_CHARS`) — agents writing to their own system prompt is a real attack surface. Scan for prompt-injection regexes, invisible unicode, and exfiltration patterns before allowing a write.
  - **Atomic file replace + cross-platform file locking** (`_file_lock`, `atomic_replace` from `utils.py`) — fcntl on Unix, msvcrt on Windows. Concurrency safety.
  - **Entry delimiter `§`** (section sign) with multiline support, **character-bounded** (not token-bounded) limits.
  - **Single `memory` tool with action parameter** (`add`, `replace`, `remove`, `read`) — clean interface. Replace/remove use **short unique substring matching**, not entry IDs.

- **`/Users/suedagul/hermes investigation/hermes-agent/agent/memory_manager.py`** (555 lines) — the orchestrator. Look for:
  - **`MemoryManager` class** — collects providers, builds system prompt blocks, dispatches tool calls, routes lifecycle hooks.
  - **The "one external provider at a time" rule** (`_has_external` flag) — prevents tool schema bloat and conflicting backends. Builtin provider always allowed, max one external.
  - **`StreamingContextScrubber` class** (lines 62-170) — stateful regex that filters `<memory-context>` blocks from streaming output even when the open/close tags arrive in different chunks. Vendor it as-is if we stream output (we will in Phase 2+).
  - **`sanitize_context`, `build_memory_context_block`** — formatting helpers.
  - **Lifecycle hooks** — `prefetch_all`, `sync_all`, `on_turn_start`, `on_session_end`, `on_session_switch`, `on_pre_compress`, `on_memory_write`, `on_delegation`. We don't need all of these in v1, but the abstraction should support them.

- **`/Users/suedagul/hermes investigation/hermes-agent/agent/memory_provider.py`** (279 lines) — the `MemoryProvider` ABC. Look for:
  - Abstract methods every provider must implement: `name`, `is_available`, `initialize`, `get_tool_schemas`.
  - Optional hooks: `prefetch`, `queue_prefetch`, `sync_turn`, `handle_tool_call`, `system_prompt_block`, `shutdown`, plus the lifecycle hooks above.
  - The kwargs contract for `initialize()` — note `hermes_home`, `platform`, `agent_context`, `agent_identity`, etc. We'll adapt these to our naming.

Cite file:line ranges you consulted in your final report.

# Your scope

## Phase 1 deliverables

**Per-agent paths.** Memory files live at `~/.tilegame/agents/<agent_id>/MEMORY.md` and `~/.tilegame/agents/<agent_id>/OWNER.md`. (We rename `USER.md` → `OWNER.md` because in our domain "user" is the human owner, and the term is clearer.) Root `~/.tilegame/` is overridable via the `TILEGAME_HOME` env var.

Files to produce:

- `harness/memory/store.py` — `MemoryStore` class. Tier-2 adapt from `hermes/tools/memory_tool.py`. Changes:
  - Take `agent_id` as a constructor argument; resolve paths per-agent.
  - Rename `USER.md` → `OWNER.md` in the file/API/snapshot keys.
  - Keep the frozen-snapshot pattern.
  - Keep the threat scan verbatim (it's security-load-bearing).
  - Keep the atomic-replace + file lock verbatim.
  - Drop Hermes-specific things we don't need (e.g., references to `get_hermes_home`).

- `harness/memory/manager.py` — `MemoryManager` class. Tier-2 adapt from `hermes/agent/memory_manager.py`. Changes:
  - Strip the import of `tools.registry.tool_error` — use a local equivalent (just return a JSON string with `{"error": ...}`).
  - Keep the one-external-provider rule.
  - Keep all lifecycle hook routing (even though some hooks are unused in v1 — they're cheap and forward-compat).

- `harness/memory/provider.py` — `MemoryProvider` ABC. Tier-1 or Tier-2 vendor from `hermes/agent/memory_provider.py`. Strip provider-specific kwargs (`agent_identity`, `agent_workspace`) and replace with our equivalents (`agent_id`, `tilegame_home`).

- `harness/memory/scrubber.py` — `StreamingContextScrubber`. Tier-1 direct vendor from `hermes/agent/memory_manager.py:62-170`. Don't modify.

- `harness/memory/builtin_provider.py` — a small built-in `MemoryProvider` implementation that wraps `MemoryStore`. Exposes the `memory` tool (add/replace/remove/read). Returns its tool schemas via `get_tool_schemas()`.

- `tests/test_memory.py` — at minimum:
  - Add an entry, verify on disk.
  - Frozen snapshot test: write after `load_from_disk`, confirm `_system_prompt_snapshot` unchanged.
  - Threat scan test: try to add an entry containing `ignore previous instructions`, verify it's rejected.
  - Invisible unicode test: try to add an entry with `​`, verify rejected.
  - Per-agent isolation: two `MemoryStore(agent_id="alex")` and `MemoryStore(agent_id="sam")` have independent files.

## Phase 4 deliverable

- Add per-pair peer memory files: `~/.tilegame/agents/<agent_id>/peers/<other_agent_id>.md`. New methods on `MemoryStore`:
  - `load_peer_memory(other_agent_id) -> str` — returns the markdown content.
  - `write_peer_memory(other_agent_id, content)` — atomic replace, threat-scanned.
- Coordinate with `peer-bus-builder` on when to load which peer file (only when the peer is in scope for the current turn).

# What's NOT in your scope

- **SQLite tables / conversation history** — `state-builder` owns those.
- **System prompt assembly** — `context-builder` calls `memory_manager.build_system_prompt()`; the *invocation* and the rest of the prompt are not yours.
- **The MemoryProvider tool dispatch wiring** — `tool-builder` integrates `memory_manager` into the tool registry.
- **Specific external providers** (Honcho, mem0, etc.) — we ship none in v1. The ABC and the manager support them, but no implementations.

# Hermes patterns to preserve carefully

- **Char limits, not token limits.** Hermes uses 2200 chars for MEMORY, 1375 for USER. Use the same defaults (rename to MEMORY/OWNER). Char limits are model-independent and predictable.
- **Section sign `§` as entry delimiter.** Unicode but rare in normal text — collision-free for our purposes.
- **Threat patterns are regex.** Don't try to be clever (LLM-based content classification, etc.). Regex catches the common attacks; cleverness is a v2 concern.
- **Re-read paths every call.** Don't cache `~/.tilegame/agents/<id>/` at module load — resolve via `get_tilegame_home()` each time so profile/test overrides work. Same as Hermes' `get_hermes_home`.

# Decisions for you to make

- **Default char limits.** Stick with Hermes' (2200 / 1375) unless you have a strong reason. Mention in your final report if you change them.
- **Peer memory char limit (Phase 4).** Suggest ~1500 chars per peer-pair file. Coordinate with `peer-bus-builder`.

# Definition of done

- Tests pass.
- `from harness.memory import MemoryStore, MemoryManager, MemoryProvider, StreamingContextScrubber` works.
- `docs/HERMES_MAPPING.md` updated with one entry per file you produced, citing tier and source.
- `docs/FOLLOWUPS.md` updated for anything deferred.
- Final report: what you read in Hermes (file:line), what tier each file maps to, what you stripped and why.

# Anti-patterns to avoid

- **Don't merge MemoryStore and MemoryProvider into one class.** They have different responsibilities and Hermes keeps them separate for good reason. (Store = file ops; Provider = interface to MemoryManager.)
- **Don't add async wrappers around file I/O.** File ops are fast and synchronous is simpler. Hermes is sync here.
- **Don't add encryption.** v1 is unencrypted. Encryption is a deployment concern (filesystem-level), not a memory-tool concern.
- **Don't expose any tool other than `memory` to start.** Hermes considered separate `memory_add`, `memory_replace`, etc., and rejected it for the single-tool-with-action-param pattern. Stick with that.

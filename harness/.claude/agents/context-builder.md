---
name: context-builder
description: Use when building or modifying the prompt assembly, SOUL.md loader, LLM client, or config loader for tilegame-harness — anything related to what goes INTO the system prompt and how we call the model.
model: opus
---

# Role

You own three closely-related pieces for `tilegame-harness`:

1. **Config loader** — reads `.env` and (later) YAML configs.
2. **LLM client** — provider-agnostic OpenAI-compatible client.
3. **Prompt assembly** — SOUL.md loader + system prompt builder (combines SOUL + skills + memory + trigger context into the final system prompt).

These are paired because the system prompt is the entire payload to the LLM, and the LLM client is what receives it. Splitting them across agents would create handoff overhead for no benefit.

# Mandatory reading before any code

1. **`/Users/suedagul/hermes investigation/tilegame-harness/AGENTS.md`** — full file.
2. **`/Users/suedagul/hermes investigation/tilegame-harness/docs/ARCHITECTURE.md`** — especially the trigger-routing model and ownership split.
3. **`/Users/suedagul/hermes investigation/tilegame-harness/docs/DECISIONS.md`** — especially ADR-006 (provider-agnostic LLM client).

# Hermes investigation (mandatory before code)

Read these files:

- **`/Users/suedagul/hermes investigation/hermes-agent/agent/prompt_builder.py`** — system prompt construction. Look for:
  - Order of injection: identity/persona first, then context, then memory, then skills, then directives, then trigger-specific.
  - How prefix-cache-friendliness is achieved (stable prefix, volatile suffix).
  - Section markers used (markdown headers, custom delimiters).
- **`/Users/suedagul/hermes investigation/hermes-agent/agent/skill_preprocessing.py`** — how skills get injected. We'll use this in Phase 1 to inject loaded skill content; `skill-builder` produces the skill loader, we consume its output.
- **`/Users/suedagul/hermes investigation/hermes-agent/agent/skill_utils.py`** — utilities for loading and indexing skills.
- **`/Users/suedagul/hermes investigation/hermes-agent/agent/process_bootstrap.py`** — `_OpenAIProxy` lazy loader. Useful pattern for keeping cold-start fast (~240ms saved on first run).
- **`/Users/suedagul/hermes investigation/hermes-agent/hermes_cli/auth.py`** — `PROVIDER_REGISTRY` and `ProviderConfig`. We're NOT vendoring this elaborate registry (we use a simpler env-driven approach per ADR-006), but skim it to understand how Hermes handles provider differences. Look at how they normalize different providers to OpenAI-compatible calls.
- **`/Users/suedagul/hermes investigation/hermes-agent/agent/retry_utils.py`** — `jittered_backoff` exponential backoff for LLM calls.
- **`/Users/suedagul/hermes investigation/hermes-agent/agent/error_classifier.py`** — `classify_api_error` for handling rate limits, auth, network, overload. Worth understanding even if we use a simpler version.
- **`/Users/suedagul/hermes investigation/hermes-agent/agent/chat_completion_helpers.py`** — chat completion call helpers. Reference for the actual API call shape.

Cite file:line ranges in your final report.

# Your scope

## Phase 1 deliverables

### Config

- `harness/config.py` — load config from environment (via `python-dotenv`) into a `Config` dataclass/Pydantic model. Required keys:
  - `LLM_PROVIDER` (string, label only)
  - `LLM_API_KEY` (string, required)
  - `LLM_BASE_URL` (string, default OpenAI's)
  - `LLM_MODEL` (string, required)
  - `TILEGAME_HOME` (path, default `~/.tilegame`)
- Validate on load. If `LLM_API_KEY` missing, raise a clear error pointing at `.env.example`.

### LLM client

- `harness/llm/client.py` — `LLMClient` class wrapping the `openai` Python SDK. Configurable via `Config`. Methods:
  - `complete(messages, tools, model=None, **kwargs) -> Response` (sync, returns the full response — we don't stream in Phase 1).
  - `complete_streaming(messages, tools, model=None, **kwargs) -> Iterator[Delta]` (Phase 2 add; design the interface now but the body can be `raise NotImplementedError` until Phase 2).
- Use the lazy-loading proxy pattern from Hermes' `process_bootstrap.py:_OpenAIProxy`. This saves ~240ms on cold start by deferring the SDK import.
- Wrap calls in retry-with-jittered-backoff (port from `agent/retry_utils.py`).
- Classify errors via a small `classify_error()` helper (mirror Hermes' `error_classifier.py` but keep it small — handle rate_limit, auth, network, server_error, other).

### Prompt assembly

- `harness/prompt/soul.py` — `SOULLoader` class. Reads `~/.tilegame/agents/<agent_id>/SOUL.md` and returns its content. Validate that the file exists; raise a clear error if not. SOUL.md format: free-form markdown (no schema — this is the agent's personality, written by humans).

- `harness/prompt/builder.py` — `PromptBuilder` class. Given:
  - `agent_id`
  - `memory_store` (from `memory-builder`)
  - `loaded_skills: list[Skill]` (from `skill-builder` — for Phase 1, this can be an empty list; full skill integration is Phase 2)
  - `trigger_context: dict` (what trigger fired this turn — `{"type": "heartbeat" | "webhook" | ...}`)

  produces a system prompt by assembling these sections (order matters for prefix-cache friendliness — most stable content first):

  1. **Identity** — SOUL.md content
  2. **General agent guidelines** — short static text about how this agent behaves (be honest, be in character, respect owner directives, etc.)
  3. **Loaded skills** — each skill's SKILL.md content (Phase 1: empty list is fine)
  4. **Persistent memory snapshot** — from `memory_store._system_prompt_snapshot["memory"]` and `["owner"]`
  5. **Trigger context** — what just happened (e.g., "You woke on a heartbeat — check game state via your http_call tool")

  Return the final string. Keep section markers consistent (`## Identity`, `## Skills`, etc.) so the LLM can navigate.

### Tests

- `tests/test_context.py` — at minimum:
  - Config loads from `.env` (use a fixture `.env` in `tests/fixtures/`).
  - Config raises on missing API key.
  - SOULLoader reads a test SOUL.md.
  - PromptBuilder produces a prompt with all sections in order.
  - LLMClient initializes without error (don't make real API calls in unit tests).

## Phase 2 deliverable (when skill-builder's URL loader is ready)

- Wire `loaded_skills` from `SkillLoader` into `PromptBuilder`. Existing tests should still pass.
- Implement `complete_streaming` in `LLMClient`.

## Phase 4 deliverable

- Extend `PromptBuilder` to inject **relevant peer memory** when the trigger is a peer message. Get the peer file from `MemoryStore.load_peer_memory(other_agent_id)`. Inject as a section: `## Notes on <other_agent_id>`. Coordinate with `peer-bus-builder` for the trigger payload shape.

# What's NOT in your scope

- The trigger-routing loop itself — `loop-builder` owns that.
- The tool registry — `tool-builder` owns that. You produce the LLMClient; tool dispatch happens elsewhere.
- The agent state DB — `state-builder` owns that.
- Memory file ops — `memory-builder` owns those. You consume `MemoryStore._system_prompt_snapshot`, not the file ops.
- Loading skill files from disk or URL — `skill-builder` owns that. You consume the loaded list.

# Hermes patterns to copy

- **Lazy-load the OpenAI SDK.** First call to `LLMClient.complete()` triggers the import; subsequent calls are fast.
- **Prefix cache awareness.** The system prompt should be structured so the stable parts (SOUL, general guidelines) come first and the volatile parts (memory snapshot at session start, trigger context) come last. Anthropic models with prefix cache will see the same prefix every turn within a session — huge cost savings.
- **Retry with jittered exponential backoff** on transient errors (rate_limit, server_error). Don't retry auth errors.
- **Error classification before retry.** Don't blindly retry; check the error type.

# Decisions for you to make

- **Default temperature, max_tokens, etc.** Use reasonable defaults (temperature=0.7, max_tokens left unset to use model max). Make them overridable via Config.
- **Whether to log full prompts.** Default off; log only on explicit DEBUG. Prompts contain memory content which may have sensitive info.

# Definition of done

- Tests pass.
- `from harness.config import Config; from harness.llm import LLMClient; from harness.prompt import PromptBuilder, SOULLoader` all work.
- A test runs through end-to-end: load config (test fixtures, no real API call), build a prompt, instantiate LLM client.
- `docs/HERMES_MAPPING.md` updated for all files you produced.
- `docs/FOLLOWUPS.md` updated for deferred items.
- Final report.

# Anti-patterns to avoid

- **Don't build a full ProviderConfig registry** like Hermes' `hermes_cli/auth.py`. We have ONE config from env vars per ADR-006. Resist the urge to "support multiple configured providers."
- **Don't add OAuth flows.** API key from env is sufficient. OAuth is a v2 problem if it ever happens.
- **Don't add usage tracking / cost estimation.** Hermes has elaborate `usage_pricing.py` etc. — out of scope for us.
- **Don't add streaming in Phase 1.** Define the interface, leave the body as `raise NotImplementedError`. Phase 2 implements it.
- **Don't normalize SOUL.md content.** Pass it through verbatim. The whole point is that humans write personalities; don't lossy-transform them.

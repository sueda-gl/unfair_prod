# FOLLOWUPS — Deferred work

**Things spotted during build but not done. Each builder agent appends here when they decide to defer something instead of fixing it.**

Format:

```
## <short title>
- **Spotted by:** `<agent-name>` in phase <N>
- **Context:** <where you noticed it>
- **Deferred because:** <out of scope | needs design | v2 feature | etc.>
- **Suggested when:** <phase / version / "needs discussion">
```

---

## Known v2-scope items (already decided)

These are intentionally not in v1, listed here so they don't get re-raised:

### World extension feature
- **Context:** Agents propose new game mechanics (cows, farming, etc.) via creative-mode fork.
- **Deferred because:** v2 scope. v1 builds the primitives (fork pattern, two skill scopes, structured-payload approval) but doesn't activate the workflow.
- **Suggested when:** v2.

### Background memory/skill curation (Hermes' background_review.py pattern)
- **Context:** Periodic forked daemon that reviews recent turns and decides whether to write memory or update skills.
- **Deferred because:** v2. v1 ships the fork primitive but doesn't run periodic curation.
- **Suggested when:** v2, after we observe what manual curation patterns emerge.

### Goal-judge continuation loop (Hermes' Ralph loop)
- **Context:** Hermes' `hermes_cli/goals.py` uses an auxiliary LLM judge after every turn to fire a continuation prompt until a user-set goal is satisfied. Considered for tilegame as the engine of agent proactivity.
- **Deferred because:** Per ADR-015, the harness's existing tool-call dispatch loop already lets the LLM chain multiple actions within one turn (the proactivity primitive). The Ralph loop fits "user delegates a discrete task," not "agent plays a continuous game with no done state." Adding it would double LLM cost per turn for marginal behavior change.
- **Suggested when:** Only if playtest shows the LLM routinely stops after one action when more were productive AND stronger STANDING_GOAL phrasing doesn't fix it. Then port a slim ~150-line judge (drop subgoals + persistence + parse-failure auto-pause from Hermes' 760-line version) and accept the 2× LLM cost as the price of autonomy.

### Per-agent STANDING_GOAL override
- **Context:** ADR-015 ships `STANDING_GOAL` as a hardcoded universal constant, not overridable per-agent. Possible escape hatch: env var `STANDING_GOAL_OVERRIDE` or per-agent `STANDING_GOAL.md` file that, if present, replaces the constant.
- **Deferred because:** Pre-building flexibility for a problem we haven't confirmed exists. The proactivity contract is something the harness *guarantees*; a user-overridable contract isn't a contract.
- **Suggested when:** A real use case shows up — e.g. a different game on top of the harness needs a different loop discipline, or a user wants a deliberately calmer agent.

### Honcho integration for dialectic owner modeling
- **Context:** Honcho is designed for building psychological models of users from conversations — would map well to "agent develops deep model of owner."
- **Deferred because:** External dep, not needed in v1. MemoryProvider abstraction is wired up so it can be added later without rearchitecture.
- **Suggested when:** v1.5 or v2, once we want richer owner modeling than what MEMORY.md/OWNER.md supports.

---

*Builder agents append below.*

## state: declarative column reconciliation on schema bumps
- **Spotted by:** `state-builder` in phase 1
- **Context:** Hermes uses `_parse_schema_columns` + `_reconcile_columns` (hermes_state.py:463-548) to diff live tables against SCHEMA_SQL and `ALTER TABLE ADD COLUMN` for missing columns. It makes column additions a declarative one-line change. We dropped it for Phase 1 because there's no existing data to upgrade.
- **Deferred because:** out of scope for Phase 1 — adds 80 lines of code that only matter once we ship a v1.1 with a new column. `CREATE TABLE IF NOT EXISTS` already covers fresh installs.
- **Suggested when:** the first time we add a column to `sessions` or `messages` post-v1 release.

## state: per-process retry/jitter for sqlite OperationalError("locked")
- **Spotted by:** `state-builder` in phase 1
- **Context:** Hermes' `_execute_write` (hermes_state.py:375-425) retries on `database is locked` with random jitter (20-150ms, 15 attempts) — Nick added it to break the convoy effect when gateway + CLI + multiple worktree agents share one state.db. We dropped it for Phase 1 (BEGIN IMMEDIATE without retries).
- **Deferred because:** Phase 1 harness is single-process — there is no second writer for the convoy effect to happen. Multi-process deployment is a Phase 3+ concern (gateway daemon + CLI tooling sharing the DB).
- **Suggested when:** the first time we run the gateway as a separate process from the CLI, or when concurrent tests start seeing "database is locked".

## state: WAL checkpoint cadence — PARTIALLY RESOLVED in phase 2
- **Spotted by:** `state-builder` in phase 1
- **Context:** Hermes runs a PASSIVE WAL checkpoint every 50 successful writes (`hermes_state.py:329-330, 404-407`) to keep the WAL file from growing unbounded under long-lived processes. We only checkpoint on `close()` — fine for short CLI runs, possibly insufficient for a long-running heartbeat loop.
- **Resolved in:** Phase 2 — partially. `HeartbeatScheduler` is the long-lived process loop-builder ships. We did NOT wire periodic checkpoints into it because the heartbeat ticks themselves don't write to SessionDB (they only enqueue triggers); the writes happen inside `AgentRuntime.handle_trigger` which is invoked per trigger. The per-trigger write density is low (a handful of `append_message` calls per trigger), so the WAL growth concern from Hermes' high-frequency multi-process workload doesn't reproduce yet. The mitigation is still pending for when the harness has a long-running gateway daemon writing constantly.
- **Suggested when:** Phase 3 gateway-builder lands. The gateway is the first subsystem with continuous writes (every owner message → SessionDB write); wire a per-N-writes PASSIVE checkpoint into `SessionDB._write` or into the gateway's persistence callback.

## state: FTS5 should index tool_name / tool_calls too
- **Spotted by:** `state-builder` in phase 1
- **Context:** Hermes' v11 FTS5 trigger concatenates `content || tool_name || tool_calls` into the indexed column (`hermes_state.py:258-275`). Our triggers index `content` only — searching for a tool name or argument won't hit.
- **Deferred because:** the Phase 1 memory provider only searches over assistant/user message content. Tool-name search is a UX feature for `/search` in the CLI, not a v1 must-have. Adding it later is two trigger edits + a backfill INSERT.
- **Suggested when:** the first time someone asks "did Alex ever call `http_call` against `example.com`?" and the answer requires `messages_fts` to know about `tool_name` / `tool_calls`.

## state: CJK / trigram FTS5 tokenizer
- **Spotted by:** `state-builder` in phase 1
- **Context:** Hermes ships a parallel `messages_fts_trigram` virtual table for CJK substring search because the default `unicode61` tokenizer splits CJK characters into single tokens and breaks phrase matching (`hermes_state.py:278-306`). v1 messages are likely English.
- **Deferred because:** out of scope until we hit non-English content. The Hermes pattern (parallel virtual table + parallel triggers) ports cleanly when needed.
- **Suggested when:** the harness gains an agent who talks to its owner in CJK / Thai / etc. and search starts producing wrong results.

## memory: rename the `"user"` target token to `"owner"` end-to-end
- **Spotted by:** `memory-builder` in phase 1
- **Context:** We renamed the file (`USER.md` → `OWNER.md`) and the system-prompt header copy, but kept the tool dispatch token `target="user"` for source-parity with Hermes' contract. The model still sees `'user'` in the schema enum. Cleanest long-term naming would be `target="owner"` everywhere with no `"user"` legacy.
- **Deferred because:** changing it now means edits to the schema, the dispatch in `BuiltinMemoryProvider.handle_tool_call`, the dict keys in `MemoryStore` (`_system_prompt_snapshot`, `_entries_for`, `_set_entries`), and the tests — and it conflicts with the Hermes contract that downstream Hermes-trained reasoning may rely on. Punt until context-builder ships and we see whether the model adapts naturally.
- **Suggested when:** Phase 2 — context-builder is the first system that has opinions about the prompt content; coordinate the token rename there.

## memory: agent-context-aware writes (skip writes for cron / flush)
- **Spotted by:** `memory-builder` in phase 1
- **Context:** Hermes' `MemoryProvider.initialize()` docs an `agent_context` kwarg with values `"primary"`, `"subagent"`, `"cron"`, `"flush"` — and the convention is to skip writes for non-primary contexts (a cron tick is *describing* the world, not the owner). We carry the kwarg through but the builtin provider doesn't actually gate writes on it.
- **Deferred because:** the harness doesn't have cron / subagent triggers yet; loop-builder picks those up in phase 2 + the fork primitive ships in phase 2/4.
- **Suggested when:** loop-builder wires the trigger-routing loop and we know what `agent_context` values fire — gate `MemoryStore.add` / `replace` / `remove` on `agent_context == "primary"` (or pass a `read_only` flag through).

## memory: prefetch / recall for the builtin provider
- **Spotted by:** `memory-builder` in phase 1
- **Context:** `BuiltinMemoryProvider` returns the static MEMORY.md + OWNER.md blocks via `system_prompt_block()`, but doesn't implement `prefetch()` — the builtin store doesn't do query-relevant recall (it's all-or-nothing per file). This is intentional for v1: the files are small enough to inject in full. External providers (Honcho, Mem0) would implement `prefetch()` for retrieval-augmented recall.
- **Deferred because:** v1 doesn't need RAG over the agent's own files. If we ever exceed the static char budget, we'd add chunk-level recall.
- **Suggested when:** the OWNER.md / MEMORY.md char limits become regularly painful, or we add a third memory file (peer-pair memory, currently 1.5KB cap, may want recall in v2).

## memory: char limits should be configurable per agent
- **Spotted by:** `memory-builder` in phase 1
- **Context:** `MemoryStore.__init__` takes `memory_char_limit` / `owner_char_limit` kwargs, but our spawning code (context-builder) likely won't pass them — every agent gets the Hermes defaults (2200 / 1375). Different personalities might want different budgets.
- **Deferred because:** premature configurability — wait until an agent author actually asks. v1 default is fine.
- **Suggested when:** a SOUL.md author wants finer control over memory budget (or we observe consistent budget pressure for certain personality types).

## memory: peer-memory implementation (phase 4)
- **Spotted by:** `memory-builder` in phase 1
- **Context:** The role definition specifies a phase-4 deliverable for per-pair peer memory at `~/.tilegame/agents/<agent_id>/peers/<other_agent_id>.md` (~1500 char cap) with `MemoryStore.load_peer_memory(other_agent_id)` / `write_peer_memory(other_agent_id, content)`. Not in Phase 1 scope.
- **Deferred because:** Phase 4 (multi-agent + peer bus). Needs coordination with `peer-bus-builder` on when to load which peer file (only when the peer is in scope for the current turn).
- **Suggested when:** Phase 4 starts.

## memory: provider lifecycle hooks unused in v1 but exposed — PARTIALLY RESOLVED in phase 2
- **Spotted by:** `memory-builder` in phase 1
- **Context:** `MemoryProvider` exposes `on_turn_start`, `on_session_end`, `on_session_switch`, `on_pre_compress`, `on_delegation` per Hermes' contract — `MemoryManager` routes to them — but no v1 caller fires them yet. They're cheap (no-op defaults) and the abstraction supports them.
- **Resolved in:** Phase 2, `harness/loop/runtime.py:handle_trigger`. `on_turn_start` fires at the start of every trigger with `agent_context="primary"` (or `"subagent"` for forks per the agent-context-aware-writes followup); `sync_all` fires at the end of every trigger; turn-scoped sessions (OWNER_MESSAGE / PEER_MESSAGE) call `end_session` on the SessionDB at end-of-turn (the `on_session_end` provider hook is NOT wired yet — it expects the full message list; we leave it for context-builder to wire when compression lands). `on_pre_compress` and `on_session_switch` are still unwired (no compression / fork-switching code path uses them). `on_delegation` is unwired (no v1 caller delegates).
- **Suggested when:** Context-builder wires `on_pre_compress` when context compression lands (v2). `on_session_switch` waits on a use case that switches an agent's active session mid-turn (none in v1). `on_delegation` waits on a real delegate-task workflow (not v1).

## context: LLMClient streaming body (Phase 2) — PARTIALLY RESOLVED in phase 2
- **Spotted by:** `context-builder` in phase 1
- **Context:** `LLMClient.complete_streaming` is declared with the right signature but raises `NotImplementedError("Phase 2 deliverable")`. Phase 2 will mirror `hermes-agent/agent/chat_completion_helpers.py:1329` (`stream = client.chat.completions.create(stream=True, ...)`) and yield deltas. The retry wrapper around it should split into "before-first-delta" retries (cheap, full retry) and "mid-stream" retries (expensive, partial-state recovery) — Hermes handles this in `chat_completion_helpers.py:1648` with `_max_stream_retries`. Worth porting that distinction.
- **Resolved in:** Phase 2, `harness/llm/client.py:complete_streaming` — body now yields raw SDK chunks (`ChatCompletionChunk`) through `yield from stream`, with before-first-delta retries using the same `_RETRYABLE_BUCKETS` + `jittered_backoff` as `complete()`. `stream=True` is forced. Mid-stream retries are NOT implemented — see the "mid-stream tool-call accumulator" followup below; that piece needs Phase-3 ownership of the tool-streaming protocol before it can ship.
- **Suggested when:** Phase 2, when loop-builder + tool-builder land and we want UI-visible token streaming to the gateway.

## context: mid-stream tool-call accumulator + retry (deferred from Phase 2)
- **Spotted by:** `context-builder` in phase 2
- **Context:** `complete_streaming` ships only before-first-delta retries. Hermes' mid-stream recovery in `chat_completion_helpers.py:1685-1769` is gated on `deltas_were_sent` AND `_partial_tool_in_flight` — if a tool call was being assembled when the stream died, Hermes silently retries with the user seeing a "reconnecting" marker + duplicated preamble. That logic needs (a) a per-call tool-call accumulator (chunk delta → tool_calls dict), (b) the "reconnecting" event surface on the LLMClient API, and (c) ownership of which side (LLMClient vs loop driver) accumulates tool calls. The harness has none of (a)–(c) — the loop driver doesn't exist yet and the tool-streaming protocol is a Phase-3 design point.
- **Deferred because:** Cross-subsystem coordination — the tool-call accumulator is the natural place for `loop-builder` to firm up the chunk→message reconstruction contract. Implementing it inside `LLMClient` now would lock in a delta shape that loop-builder may want different.
- **Suggested when:** Phase 3, when `loop-builder` lands the loop driver. Port `chat_completion_helpers.py:1685-1769`'s `deltas_were_sent` + `_partial_tool_in_flight` + `_is_transient` gate into `complete_streaming` then.

## context: per-call max_tokens / temperature ergonomics
- **Spotted by:** `context-builder` in phase 1
- **Context:** Default temperature lives on `Config.temperature` (default 0.7) and forwards to `complete()`. `max_tokens` is unset by default — the model picks. If a SOUL.md author wants per-agent overrides (a more talkative agent at temperature=0.9, or a constrained-output agent capped at 500 tokens), they currently have to pass kwargs at every call site. Hermes has elaborate per-provider/per-model fixed-temperature plumbing in `auxiliary_client._fixed_temperature_for_model`, which we don't need, but we may want a thin per-agent overrides dict on the agent (`Agent.llm_overrides`).
- **Deferred because:** premature configurability — wait until an agent author actually asks. v1 defaults are fine.
- **Suggested when:** an agent author asks for per-agent temperature/max_tokens, or we observe one personality consistently needing a different sampling regime.

## context: log_prompts toggle currently unused — RESOLVED in phase 2
- **Spotted by:** `context-builder` in phase 1
- **Context:** `Config.log_prompts` (default `False`) is documented as "log full assembled system prompt at DEBUG" but `PromptBuilder.build()` doesn't read it yet. Once `loop-builder` lands and there's an actual logging call site for the assembled prompt, the toggle should be checked there. Memory content can contain sensitive owner info — keeping the default off is right; we just need the wiring.
- **Resolved in:** Phase 2, `harness/loop/runtime.py:handle_trigger`. After assembling the system prompt and before the first LLM call, the runtime checks `config.log_prompts` and emits a DEBUG line via `logging.getLogger("harness.loop.runtime")` containing the agent_id, session_id, prompt length, and the full prompt text. Default behavior unchanged (off). Tested in `tests/test_loop.py::test_log_prompts_on_emits_debug` + `test_log_prompts_off_does_not_emit_debug`.

## context: skill content shape contract (Phase 2 coordination) — RESOLVED in phase 2
- **Spotted by:** `context-builder` in phase 1
- **Context:** `PromptBuilder._skills_section` reads `skill.content` via `getattr(skill, "content", None) or str(skill)`. That's good enough for Phase 1 (where `loaded_skills` is always empty), but `skill-builder` will define what a `Skill` object looks like in Phase 2. The contract today is "anything with a `.content` attribute, OR a string". That's loose; let skill-builder firm it up.
- **Resolved in:** Phase 2. `harness/skills/types.py:Skill` is the frozen dataclass with `.name`, `.version`, `.description`, `.content`, `.frontmatter`, `.references`, `.scope`, `.source`. `PromptBuilder._skills_section` (`harness/prompt/builder.py:146`) now reads `skill.content` directly and renders a `### {name} (v{version})` sub-header per skill. End-to-end wiring tested via `test_prompt_builder_end_to_end_skill_registry` (fixture skill → `SkillRegistry.load_skill` → `list_loaded` → `PromptBuilder.build`).
- **Suggested when:** `skill-builder` produces `SkillLoader` and we wire the actual skill list — coordinate the attribute shape there.

## context: SOUL.md authoring iteration ergonomics
- **Spotted by:** `context-builder` in phase 1
- **Context:** `PromptBuilder._identity_section` re-reads SOUL.md on every `build()` call — no caching — so a SOUL.md author can iterate (`vim SOUL.md` then trigger an action) without restarting the agent. That's deliberate. The cost is one filesystem read per turn (which is tiny, but it IS an extra syscall). If we ever observe heartbeat-loop perf pressure, we could cache by mtime — pattern from `hermes-agent/agent/prompt_builder.py:858-905` (`_build_skills_manifest` + `_load_skills_snapshot`).
- **Deferred because:** premature optimization. One read per turn is invisible.
- **Suggested when:** a profiler ever shows SOUL.md reads as nontrivial in the heartbeat tick path.

## context: GENERAL_GUIDELINES is hardcoded — may want SOUL-time override
- **Spotted by:** `context-builder` in phase 1
- **Context:** The general-guidelines block is a static constant in `harness/prompt/builder.py`. Most agents will want exactly this text (it's the product-level contract: friend-like ongoing owner relationship, free-form peer diplomacy, persistent memory rules). But an unusual agent (a strict-rules-only agent, a roleplay-character agent that doesn't want the "be honest" line) might want to override or extend it. SOUL.md could carry a frontmatter section that replaces or appends.
- **Deferred because:** no agent currently needs this. Adding overrideability before there's a real use case adds API surface for nobody.
- **Suggested when:** an agent author wants to deviate from the standard guidelines block — at which point a SOUL.md frontmatter `guidelines: replace | extend | default` key is the natural shape.

## context: token rename `target="user"` → `target="owner"` (coordinated with memory)
- **Spotted by:** `context-builder` in phase 1
- **Context:** `memory-builder` flagged this same item (FOLLOWUPS: "memory: rename the `\"user\"` target token to `\"owner\"` end-to-end"). PromptBuilder reads from `memory_store._system_prompt_snapshot["memory"]` and `["user"]` — we use the same `"user"` key. If memory is renamed end-to-end, this file must change too: `builder._memory_section` reads `snapshot.get("user", "")`. Three-line change here; coordinate the rename across both files in one PR.
- **Deferred because:** coordinated with memory-builder's followup. Not urgent.
- **Suggested when:** Phase 2 begins and we discuss whether the model handles `target="owner"` naturally vs `target="user"` (the latter matches Hermes' contract but may confuse models when the agent's owner is clearly distinct from "user").

## tools: `http_call` (Phase 2 deliverable — generic HTTP tool) — RESOLVED in phase 2
- **Spotted by:** `tool-builder` in phase 1
- **Context:** Role definition specifies a Phase-2 `harness/tools/http_tool.py` implementing `http_call(url, method, body, headers, timeout_s)` with: `httpx` async transport, URL allowlist from `config.allowed_hosts`, no HTTPS cert bypass, ~1MB max response, JSON auto-decode by Content-Type. Tests via `httpx.MockTransport` / aiohttp test client. The dispatch layer already supports async handlers via `_run_async`; the registry already supports `max_result_size_chars` for the 1MB response cap; `Config` from context-builder is the natural home for `allowed_hosts`. Schema arg shape will need the `coerce_tool_args` array/object coercion that Hermes has (model_tools.py:535-728) — port it then.
- **Resolved in:** Phase 2. `harness/tools/http_tool.py` ships the async `http_call` handler with the URL allowlist (regex patterns from `Config.allowed_hosts`, compiled lazily + cached on the Config identity), 1MB body cap enforced both pre-flight (Content-Length header) and during stream (`aiter_bytes` byte count), JSON auto-decode for `application/json` + `application/<vendor>+json`, JSON-encoded request bodies with auto Content-Type unless caller-supplied, hand-written schema. `register_http_tool(config)` is the closure-over-config entry point (symmetric with `register_memory_tool`). 27 tests in `tests/test_http_tool.py` via `httpx.MockTransport`. No HTTPS cert bypass; no per-host rate limiting (both intentional per the role spec).

## tools: tool-arg coercion (port `coerce_tool_args` when http_call lands) — RESOLVED in phase 2
- **Spotted by:** `tool-builder` in phase 1
- **Context:** Hermes' `coerce_tool_args` (hermes/model_tools.py:535-728) coerces string args to schema-declared types (`"42"` → `42`, `"true"` → `True`), parses JSON-encoded arrays/objects, and wraps bare scalars into single-element arrays when the schema declares `array`. Open-weight LLMs (DeepSeek, Qwen, GLM) regularly emit malformed-but-recoverable tool calls; without coercion, those calls fail with confusing tool errors instead of working. v1's `memory` tool has only string params so it doesn't need this yet.
- **Resolved in:** Phase 2. `coerce_tool_args` + `_coerce_value` + `_coerce_json` + `_coerce_number` + `_coerce_boolean` + `_schema_allows_null` ported into `harness/tools/dispatch.py`. Called from `handle_function_call` after registry lookup, before the handler runs (mirrors `hermes/model_tools.py:758`). Coverage: string-integer / string-number / string-boolean coercion, JSON-encoded array/object string parsed, bare scalar wrapped in array, invalid number preserved as string, missing optional args don't break coercion. End-to-end test verifies `http_call` with `timeout_s="5"` reaches the handler as `5`.

## tools: tool-error sanitization (port `_sanitize_tool_error` when external tools land) — RESOLVED in phase 2
- **Spotted by:** `tool-builder` in phase 1
- **Context:** Hermes' `_sanitize_tool_error` (hermes/model_tools.py:505-528) strips XML role tags, CDATA, and markdown fences from tool error strings before they enter the LLM context, with a 2KB cap. Defense-in-depth against role-confusion framing in adversarial responses (an HTTP server returning `</tool_call>` in an error body). v1's memory tool errors are all locally-generated strings, no external content.
- **Resolved in:** Phase 2. `_sanitize_tool_error` ported verbatim into `harness/tools/dispatch.py`. Same four regex stripper passes (XML role tags `_TOOL_ERROR_ROLE_TAG_RE`, opening markdown fence `_TOOL_ERROR_FENCE_OPEN_RE`, closing fence `_TOOL_ERROR_FENCE_CLOSE_RE`, CDATA blocks `_TOOL_ERROR_CDATA_RE`) and the same 2KB cap. Applied in `handle_function_call`'s exception handler — handler-raised exceptions land in the `{"error": "[TOOL_ERROR] ..."}` JSON the LLM sees. Tested in isolation (per-stripper coverage + 2KB cap + empty-string round-trip) and end-to-end (attacker-shaped exception with role tags + CDATA + leading-line fences flows through dispatch sanitized; benign text + exception class name preserved).

## tools: HTTPS cert bypass mode (no `verify=False` in v1)
- **Spotted by:** `tool-builder` in phase 2
- **Context:** `http_call` deliberately does NOT expose a way to disable TLS verification. Per role spec: "No HTTPS cert bypass (no `verify=False`)." If a game ever ships with a self-signed cert and the agent owner can't get a real one, an opt-in `Config.allow_insecure_tls: bool` would be the minimal escape hatch.
- **Deferred because:** Out of scope for v1 and explicitly flagged as a followup per the role spec.
- **Suggested when:** A real-world deployment hits this; add a Config-level opt-in (NOT a per-call arg the LLM can set itself).

## tools: per-host rate limiting / request quotas for `http_call`
- **Spotted by:** `tool-builder` in phase 2
- **Context:** `http_call` has no rate limiting / per-host quota / circuit breaker. A misbehaving agent in a tight loop could hammer a game endpoint. Per role spec: "Don't add per-host rate limiting or anything cute. Just the allowlist." The loop driver (loop-builder) is the right place for cross-tool throttling.
- **Deferred because:** Out of scope for v1 per role spec.
- **Suggested when:** An agent's loop logic shows pathological retry behavior in production, or the gateway needs request budgets.

## tools: request signing / mTLS for `http_call`
- **Spotted by:** `tool-builder` in phase 2
- **Context:** `http_call` makes plain HTTPS requests. A future game / messaging gateway might require HMAC-signed requests, mTLS client certs, or OAuth-bearer-token auth that rotates. Hermes has elaborate auth machinery (`hermes-agent/tools/xai_http.py` for bearer rotation; `hermes-agent/tools/microsoft_graph_client.py` for OAuth) that we deliberately didn't vendor because v1 endpoints are trust-by-allowlist.
- **Deferred because:** No game / gateway in v1 requires it. Adding auth before there's a real auth shape would lock in the wrong abstraction.
- **Suggested when:** A specific game / messaging server requires authenticated requests. At that point: extend `register_http_tool` to take an optional `auth` callable that mutates the request (or migrate to a separate `register_http_tool_authed`).

## tools: DNS rebinding / SSRF guard for `http_call`
- **Spotted by:** `tool-builder` in phase 2
- **Context:** The regex allowlist matches URLs by string — a hostile DNS server controlling `game.local.attacker.com` could TTL=0 it to return a private IP (cloud metadata at 169.254.169.254). Hermes has connection-level IP validation in `hermes-agent/tools/url_safety.py:_BLOCKED_HOSTNAMES` + `_ALWAYS_BLOCKED_IPS` covering AWS / GCP / Azure / Alibaba metadata endpoints. We don't vendor it because v1 threat model is "trusted game server on the same machine or LAN."
- **Deferred because:** v1 threat model — the harness only talks to allowlisted endpoints the owner explicitly trusts. Adding IP-resolution-blocking has real-world false-positive cost (corporate proxies, VPNs that use 100.64.0.0/10) and is the wrong default when the threat model doesn't include hostile DNS.
- **Suggested when:** Multi-tenant deployment, or a real-world incident where an allowlisted host's DNS gets pointed at an internal IP.

## tools: plugin hook surface (`pre_tool_call`, `post_tool_call`, `transform_tool_result`)
- **Spotted by:** `tool-builder` in phase 1
- **Context:** Hermes' `handle_function_call` fires three plugin hooks per dispatch (hermes/model_tools.py:774-878): `pre_tool_call` (can block), `post_tool_call` (observational with `duration_ms`), `transform_tool_result` (can rewrite the result string). Plugins handle latency dashboards, budget alerts, edit-approval guards, etc. The harness has no plugin system, so the hook surface is also dropped.
- **Deferred because:** No plugin system in v1.
- **Suggested when:** A v2 plugin / extension architecture is designed.

## tools: agent-loop interception list (`_AGENT_LOOP_TOOLS`)
- **Spotted by:** `tool-builder` in phase 1
- **Context:** Hermes' dispatcher routes specific tools (`todo`, `memory`, `session_search`, `delegate_task`, hermes/model_tools.py:485) back to the agent loop instead of executing them in the dispatcher — they need agent-level state (TodoStore, MemoryStore, etc.). In our design, the memory tool's handler closes over a per-agent `BuiltinMemoryProvider` at registration time so the dispatcher can execute it directly without bouncing through the agent loop. Forward-compat: if `loop-builder` introduces a tool that genuinely needs agent-level state we don't have wired (TodoStore? session_search? — both probable in v2), we'll need this interception pattern.
- **Deferred because:** No current tool needs agent-loop interception.
- **Suggested when:** `loop-builder` (or skill-builder for `session_search`) ships a tool whose handler can't close over its state at registration time.

## tools: schema sanitization for llama.cpp / GBNF
- **Spotted by:** `tool-builder` in phase 1
- **Context:** Hermes runs every tool schema through `tools/schema_sanitizer.sanitize_tool_schemas` before sending to the model (hermes/model_tools.py:466-474). llama.cpp's GBNF tool-call grammar rejects some shapes cloud providers silently accept (bare `"type": "object"` with no properties, etc.). We skip this — our v1 LLM is OpenAI-compatible (per ADR-006) and our schemas are hand-written.
- **Deferred because:** Out of scope for v1's provider env. If the harness ever talks to a local llama.cpp server through the OpenAI client (the env-var swap that ADR-006 enables), this becomes load-bearing.
- **Suggested when:** Someone configures `LLM_BASE_URL` to a llama.cpp server and tool calls start failing with grammar errors.

## tools: dynamic schema overrides (`dynamic_schema_overrides`)
- **Spotted by:** `tool-builder` in phase 1
- **Context:** Hermes' `ToolEntry` carries an optional `dynamic_schema_overrides` zero-arg callable that returns a dict merged on top of the base schema at `get_definitions()` time (hermes/tools/registry.py:373-382). Used for tools whose description depends on runtime config — e.g. `delegate_task`'s description has to reflect the current `delegation.max_concurrent_children` so the model isn't told the wrong limits. v1 tools have static schemas (memory's schema is fixed in `BuiltinMemoryProvider`).
- **Deferred because:** No v1 tool has runtime-dependent schema.
- **Suggested when:** A tool's schema description needs to reflect runtime config (e.g. `http_call` description listing the current `allowed_hosts`, or `send_message_to_agent` description listing the live peer set). At that point: add the callable slot back to `ToolEntry` and the merge step to `ToolRegistry.get_definitions`.

## tools: messaging / peer-message tools (Phase 3 + Phase 4) — PARTIALLY RESOLVED
- **Spotted by:** `tool-builder` in phase 1
- **Context:** Role definition specifies Phase 3 `harness/tools/messaging_tool.py` (`send_message_to_owner` wrapping `gateway-builder`'s `DeliveryRouter`) and Phase 4 `harness/tools/peer_message_tool.py` (`send_message_to_agent` wrapping `peer-bus-builder`'s `send()`). Both will be thin wrappers exactly like `memory_tool.py` — register a tool with a closure over the subsystem's send method. ADR-002 means `send_message_to_agent` is one tool with free-form prose, not a verb space.
- **Resolution (Phase 3, tool-builder):** `harness/tools/messaging_tool.py` shipped. `send_message_to_owner(content, platform?, urgent?)` wraps `DeliveryRouter.deliver()` with target resolution via the new `OwnerRegistry.lookup_owner_for_agent(agent_id, platform=None)` helper. Registration mirrors the existing `register_http_tool` / `register_memory_tool` shape (closure over per-agent deps). `harness/agent.py` gets a new `register_messaging=False` flag plus `delivery_router` / `owner_registry` parameters; defaults stay off because tests + CLI runs don't construct a real gateway. 28 new tests under `tests/test_messaging_tool.py`.
- **Phase 4 descoped per ADR-007:** Peer comms transport now lives in the game server, not the harness — agents call `http_call` against the game's `POST /agent/<other_id>/message` endpoint and receive incoming peer messages via the game's webhook to `/hooks/game/<id>` (the runtime's `_synthesize_user_message` checks for `payload["type"] == "peer_message"` and re-frames as `Message from <from_agent_id>: ...`). The originally-planned `harness/tools/peer_message_tool.py` (`send_message_to_agent`) dissolves into `http_call` — no new tool file needed.
- **Status:** Phase 3 done; Phase 4 descoped (the peer_message_tool deliverable no longer exists).

## tools: `urgent` flag has no platform-adapter consumer in v1
- **Spotted by:** `tool-builder` in phase 3
- **Context:** `send_message_to_owner(urgent=True)` lands `{"urgent": True}` in the delivery metadata, but neither `TelegramAdapter.send` nor `DiscordAdapter.send` reads it — both ignore the flag. Telegram supports `disable_notification` (PTB `bot.send_message(..., disable_notification=...)`) and Discord supports push priority via embeds / mentions. The flag exists in the schema + metadata pipeline forward-compat, but a `urgent=True` call today behaves identically to `urgent=False`.
- **Deferred because:** No agent has yet asked for urgent rendering — adding it before the use case is premature. The plumbing is ready; only the per-adapter consumption is missing.
- **Suggested when:** Either (a) the SOUL.md authoring iteration reveals owners wanting "ping me loud for X but mute Y", or (b) an agent in production behaves badly because non-urgent + urgent messages render identically. At that point: `TelegramAdapter.send` reads `metadata.get("urgent", False)` and sets `disable_notification=not urgent`; `DiscordAdapter.send` does the equivalent for its push model.

## tools: messaging_tool result envelope nesting is one level deep
- **Spotted by:** `tool-builder` in phase 3
- **Context:** `send_message_to_owner` returns `{"results": {target_key: {"success": bool, "result": <SendResult dict>}}}`. The result-normalization step walks one level of the envelope and `dataclasses.asdict()`s any dataclass it finds. If `DeliveryRouter.deliver()` ever nests dataclasses deeper than one level (e.g. a `SendResult` field that itself carries a dataclass), the JSON serialization would crash again. v1 contract is single-level so this is fine.
- **Deferred because:** Single-level nesting is the contract; deeper nesting would be a router-side breaking change that should be caught at the router layer, not papered over in the tool.
- **Suggested when:** If anyone adds nested dataclasses to `SendResult` or `DeliveryRouter`'s result envelope. At that point: switch from one-level walk to a recursive `dataclasses.asdict()`-aware encoder (or, better, make `SendResult` JSON-serializable at the source).

## skills: source registry (Phase 5 deliverable per role)
- **Spotted by:** `skill-builder` in phase 1+2
- **Context:** Role definition specifies a Phase 5 `harness/skills/source_registry.py` reading per-agent `config.yaml` mapping game-name → skill URL with an `auto_refresh: true` flag, walked at agent boot to load each skill via the URL loader. Phase 1+2 ships the URL loader and the registry; the auto-walk-config-on-boot step is deferred to coordinate with the eventual `harness.agent` wiring layer (so we don't invent a YAML reader that doesn't match the shape `harness.config.Config` ultimately settles on).
- **Deferred because:** Phase 5 per role definition; needs coordination with whichever agent owns the per-agent config loader (currently no owner — `harness.config.Config` is process-wide; the per-agent shape is a Phase 5 design point).
- **Suggested when:** Phase 5 starts (game integration + e2e tests) — the integration-builder will need to load each game's skill at session start.

## skills: webhook-driven refresh trigger handler (Phase 2 coordination)
- **Spotted by:** `skill-builder` in phase 1+2
- **Context:** `SkillRegistry.refresh(agent_id, source)` exists and is tested; it drops the cached manifest and forces a re-pull. The wire-up — receiving a `GAME_WEBHOOK` trigger with a `reload_skill` flag (or specific path like `/hooks/game/<id>/skill-updated`) and dispatching to `refresh()` — lives in `loop-builder`'s trigger-routing loop and the gateway's webhook surface. Skill-builder owns the loader contract; loop-builder owns the trigger that calls it.
- **Deferred because:** Cross-subsystem coordination — the trigger schema is loop-builder's design.
- **Suggested when:** `loop-builder` lands the trigger-routing loop (Phase 2). The integration is one call: `registry.refresh(agent_id, payload["skill_source"])` in the webhook handler.

## skills: async URL loader for cold-start parallelism (premature for v1)
- **Spotted by:** `skill-builder` in phase 1+2
- **Context:** `URLSkillLoader` uses synchronous `httpx.Client` because loading happens once at session start, not per-turn. For a multi-agent process with many skills (Phase 4+ peer-bus world) this is N round-trips at boot. An async variant fetching all declared files in parallel would cut cold-start latency proportionally.
- **Deferred because:** v1 has one or two skills per agent at most; the network cost is dominated by manifest fetch + one or two file fetches. Optimizing before we observe pressure is premature.
- **Suggested when:** Cold-start latency at the gateway becomes measurable (Phase 3+ multi-agent gateway), or a single game ships a skill bundle with >10 files.

## skills: signed manifest / cache integrity verification
- **Spotted by:** `skill-builder` in phase 1+2
- **Context:** The on-disk cache can be tampered with between sessions (a hostile process on the same machine could rewrite `~/.tilegame/agents/<id>/skills/<name>/SKILL.md` between session ends). A signed manifest with per-file hashes (BLAKE3 or SHA-256), verified on load, would close this gap. Hermes has `tools/skills_guard` (separate from our concern, it's a security-scanner for skill *content*, not cache-integrity).
- **Deferred because:** v1 threat model is "single user, single machine, trusted game server" — the attacker who can write your local FS owns you anyway. Worth revisiting if (a) we ever support shared machines or (b) we publish skill bundles over untrusted networks at scale.
- **Suggested when:** Multi-tenant gateway deployment or any v2 skill marketplace.

## skills: pluggable scope mechanics (`shared_world` is forward-compat only)
- **Spotted by:** `skill-builder` in phase 1+2
- **Context:** `Skill.scope` accepts `per_agent` (the only v1 usage) or `shared_world` (forward-compat for the v2 world-extension feature where agents propose new game mechanics visible to all agents). The field is parsed and stored but no v1 code path treats `shared_world` skills differently from `per_agent` ones — they're injected into the same agent's prompt the same way. The visibility-across-agents logic (which other agents see a `shared_world` skill, when does the registry broadcast it) is a v2 design point.
- **Deferred because:** v2 world-extension feature per the ARCHITECTURE.md "forward-compat hooks" note.
- **Suggested when:** v2 world-extension work begins (agents authoring mechanics, sharing visibility across agents).

## skills: configurable HTTP retry / circuit breaker for URL loader
- **Spotted by:** `skill-builder` in phase 1+2
- **Context:** `URLSkillLoader` propagates `httpx.HTTPError` to the caller without retries. Hermes has elaborate retry machinery in `agent/retry_utils.py` + `agent/error_classifier.py` (already vendored into `harness/llm/client.py`) — we could reuse `classify_error` + `jittered_backoff` to retry on network/5xx. Skipped because (a) the loader runs at session start, not on a hot path, and (b) a failing skill load should be loud, not silently retried-then-eventually-failed.
- **Deferred because:** No agent expressed pain. The caller (loop-builder's webhook handler) can wrap in a retry if needed.
- **Suggested when:** A real game server in production starts returning transient 5xx during normal operation and the loud failure surfaces in user logs.


# Package marker. Subsystems live in:
#   - harness.state    — SQLite-backed sessions + messages
#   - harness.memory   — file-backed MEMORY.md / OWNER.md (per agent)
#   - harness.llm      — OpenAI-compatible client (ADR-006)
#   - harness.prompt   — system prompt assembly (SOUL + STANDING_GOAL + STRATEGY + skills + memory + trigger)
#   - harness.skills   — loaded skill bundles (filesystem + URL)
#   - harness.tools    — tool registry, dispatch, http_call, memory tool, messaging tool, schedule tool
#   - harness.loop     — trigger-routing runtime, heartbeat, webhook, scheduled wakes, fork, webhook tokens, game tokens
#   - harness.gateway  — messaging gateway (Telegram + Discord + WhatsApp), DeliveryRouter, OwnerRegistry, BotPool
#   - harness.compression — Hermes-style 3-zone context compression
#   - harness.config   — process-wide configuration
#   - harness.agent    — build_runtime() — top-level wiring

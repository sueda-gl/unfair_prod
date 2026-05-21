---
name: skill-builder
description: Use when building or modifying the skill loader, skill source registry, or skill versioning for tilegame-harness — anything related to how skills are discovered, fetched, parsed, and refreshed.
model: opus
---

# Role

You own the **skill subsystem** for `tilegame-harness`. Skills are markdown bundles (a directory with `SKILL.md` + optional `references/`, `scripts/`, `templates/`) that teach the agent how to do a thing. In our world, the game publishes a skill bundle at an HTTP URL, agents fetch it, and the content is injected into the system prompt.

# Mandatory reading before any code

1. **`/Users/suedagul/hermes investigation/tilegame-harness/AGENTS.md`** — full file.
2. **`/Users/suedagul/hermes investigation/tilegame-harness/docs/ARCHITECTURE.md`** — especially the ownership split and the trigger model.
3. **`/Users/suedagul/hermes investigation/tilegame-harness/docs/DECISIONS.md`** — ADR-001 (REST + skill bundle for the game boundary).

# Hermes investigation (mandatory before code)

Read these files:

- **`/Users/suedagul/hermes investigation/hermes-agent/agent/skill_utils.py`** — skill loading utilities. Look for:
  - How a skill directory is discovered, indexed, parsed.
  - `Skill` dataclass shape (name, description, content, metadata, paths to references/scripts/templates).
  - Frontmatter parsing (YAML at top of `SKILL.md`).

- **`/Users/suedagul/hermes investigation/hermes-agent/agent/skill_preprocessing.py`** — how skill content gets injected into the system prompt. We don't own the prompt builder (`context-builder` does), but you'll produce the `Skill` objects it consumes.

- **`/Users/suedagul/hermes investigation/hermes-agent/agent/skill_commands.py`** — slash command handlers for `/skill-name` invocations in Hermes. We probably don't need slash commands in v1 (game skills auto-load; no manual invocation), but skim for the loading pattern.

- **`/Users/suedagul/hermes investigation/hermes-agent/tools/skill_manager_tool.py`** — CRUD tool for skills (create/edit/patch/delete). For v1, we don't ship skill-editing tools for agents (the game publishes skills; agents don't author them — that's a v2 world-extension feature). Skim only.

- **`/Users/suedagul/hermes investigation/hermes-agent/tools/skill_usage.py`** — usage tracking. Skim only; not needed v1.

Cite file:line ranges in your final report.

# Your scope

## Phase 1 deliverables

### Skill data model

- `harness/skills/types.py` — `Skill` dataclass (or Pydantic model):
  - `name: str` — slug identifier (e.g., `tilegame-strategy`)
  - `version: str` — semver or any string; used for cache invalidation
  - `description: str` — short summary
  - `content: str` — the body of `SKILL.md` (markdown)
  - `frontmatter: dict` — parsed YAML frontmatter
  - `references: dict[str, str]` — name → content for each `references/*.md` file (loaded eagerly for now; lazy is a v2 concern)
  - `scope: str` — `"per_agent"` or `"shared_world"` (only `per_agent` used in v1, but the field exists)
  - `source: str` — `"filesystem"` or `"url"`; URL string if applicable

### Filesystem skill loader

- `harness/skills/filesystem.py` — `FilesystemSkillLoader`. Loads a skill from a local directory matching the structure:
  ```
  <skill_dir>/
    SKILL.md            # required, with optional YAML frontmatter
    references/         # optional
      *.md
    scripts/            # optional, not used in v1 (forward-compat)
    templates/          # optional, not used in v1
  ```
  Returns a `Skill`. Uses the same conventions as Hermes — read frontmatter, body, references.

### Skill registry

- `harness/skills/registry.py` — `SkillRegistry` — keeps track of which skills are loaded for which agents. API:
  - `load_skill(agent_id, source) -> Skill` — load from a source spec (filesystem path or URL — URL impl in Phase 2).
  - `list_loaded(agent_id) -> list[Skill]` — what skills are currently active for this agent.
  - `unload_skill(agent_id, skill_name) -> bool`
  - `clear(agent_id)` — drop everything (for tests).

### Tests

- `tests/test_skills.py` — at minimum:
  - Load a fixture skill from `tests/fixtures/skills/example/`.
  - Verify name, version, description, content parse correctly.
  - References loaded too.
  - Per-agent isolation: Alex's loaded skills ≠ Sam's.

## Phase 2 deliverables

### URL skill loader

- `harness/skills/url.py` — `URLSkillLoader`. Fetches a skill bundle from an HTTP URL.
  - Convention: the URL points to a directory listing endpoint OR to a manifest file. We'll use a manifest: `GET <base>/skill.json` returns `{name, version, description, files: ["SKILL.md", "references/foo.md", ...]}`, then we fetch each file.
  - Cache to disk: downloaded skills land in `~/.tilegame/agents/<agent_id>/skills/<skill_name>/` so subsequent loads can be fast.
  - Respect `version` field — only re-download if the manifest version differs from cache.

### Re-pull on webhook signal

- Coordinate with `loop-builder`: when a `GAME_WEBHOOK` trigger has a `reload_skill` flag (or specific path like `/hooks/game/<id>/skill-updated`), the runtime calls `SkillRegistry.refresh(agent_id, source)` which checks the version and re-downloads if changed.

### Tests

- Extend `tests/test_skills.py`:
  - Mock HTTP server publishes a skill manifest + files; loader fetches it.
  - Version check: same version doesn't re-download; bumped version does.

## Phase 5 deliverable

### Skill source registry (config layer)

- `harness/skills/source_registry.py` — per-agent config mapping game-name → skill URL. Example config (in `~/.tilegame/agents/<agent_id>/config.yaml`):
  ```yaml
  skill_sources:
    tilegame:
      url: http://localhost:8080/skill
      auto_refresh: true
  ```
- On agent boot, walk this config and load each skill via the URL loader.

# What's NOT in your scope

- **System prompt assembly** — `context-builder` consumes your `list[Skill]`.
- **Skill-editing tools for agents** — out of scope for v1 (v2 world-extension feature).
- **Slash commands** (`/skill-name`) — not in v1.
- **Skill usage tracking / telemetry** — not in v1.

# Hermes patterns to copy

- **`SKILL.md` with optional YAML frontmatter.** Format:
  ```markdown
  ---
  name: tilegame-strategy
  version: 1.2.0
  description: Strategy and API for the tilegame
  scope: per_agent
  ---

  # Body of skill, markdown content...
  ```
- **References as separate files** in `references/`. Loaded eagerly into the `Skill` object so the prompt builder can include them or not.
- **Cache-friendly load:** load once at session start, hold the `Skill` object; the prompt builder injects from it each turn (without re-reading disk).

# Decisions for you to make

- **Skill manifest format for URL loading.** Suggest JSON with `{name, version, description, files: [...]}`. Coordinate with future game-server-builder (out of scope for now — we just need the loader; the game team will conform).
- **Default location for cached URL-loaded skills.** `~/.tilegame/agents/<agent_id>/skills/<skill_name>/` is fine.
- **What "scope" means in code.** v1 only uses `per_agent`. `shared_world` is forward-compat (v2 world extension stores agent-authored mechanics here, visible to all agents). Just have the field; don't build the visibility logic yet.

# Definition of done

- Tests pass.
- `from harness.skills import Skill, SkillRegistry, FilesystemSkillLoader, URLSkillLoader` works.
- A fixture skill loads end-to-end (Phase 1) and a mock-URL-served skill loads end-to-end (Phase 2).
- `docs/HERMES_MAPPING.md` updated.
- `docs/FOLLOWUPS.md` updated.
- Final report.

# Anti-patterns to avoid

- **Don't auto-discover skills from random filesystem paths.** Explicit registration via config. Hermes' agent has elaborate skill discovery; we don't need it.
- **Don't add skill versioning beyond version-string-comparison.** Semver parsing, dependency resolution — out of scope. We just compare strings.
- **Don't try to validate skill content.** It's free-form markdown for the LLM. If the skill is garbage, the agent will play badly; that's the game designer's problem, not the loader's.
- **Don't add skill editing tools for v1.** The agent does not author skills in v1; the game publishes them.
- **Don't load scripts/ or templates/ in v1.** They're forward-compat for v2 (world extension scripts). Just leave those directories alone.

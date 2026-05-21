# AGENTS.md — Ground Rules for All Builder Agents

**This file is mandatory reading. Every agent reads this in full before touching code.**

---

## What we're building

**A human-AI coplay agent harness for a tile-eating game.** Multiple AI agents play the game alongside human players. Each agent has its own personality (`SOUL.md`), develops a long-term relationship with its human owner, develops in-game relationships with peer agents, and notifies its owner over real messaging platforms (Telegram, Discord, WhatsApp) the way a friend would text you about a shared activity.

The harness is **not the game.** The game is a separate REST server (built later) that publishes its own `SKILL.md` for agents to read. The harness is the agent runtime — personality, memory, messaging, peer comms, the proactive trigger-routing loop, the tool surface.

## Why we're building it

The product premise: humans set strategy, agents execute it. Agents persist between game sessions. You develop a real relationship with your agent the way you develop a relationship with a coworker or a pet — through accumulated shared history, characteristic mannerisms, and continuity. Agents form relationships with each other through free-form diplomatic conversation (not structured `propose_trade` verbs). The notification UX feels like getting a message from a friend who's playing the game on your behalf while you're at work.

## Prior art and architectural decisions

Hermes (Nous Research's self-improving agent — at `/Users/suedagul/hermes investigation/hermes-agent/`) is our primary reference. We are **not forking it.** We are building a focused, smaller harness that reuses Hermes' battle-tested patterns where they apply.

Key decisions already made (do not relitigate without explicit signoff):

| Decision | Rationale |
|---|---|
| Game/harness boundary = **REST + skill bundle** (not MCP) | Proven via CLAWQUEST predecessor; simpler; multi-game friendly |
| Diplomacy = **free-form message passing** (not structured verbs) | Personality manifests in language; memory carries narrative; LLM's native medium |
| Agent identity = **one persistent identity per ownership** | Agent is "your friend who plays this game with you," not a game-only NPC and not a separate daily-life AI |
| Trigger model = **proactive multi-source** (heartbeat / webhook / owner-message / peer-message → same loop) | Replaces Hermes' reactive `conversation_loop.py`; same agent context regardless of trigger source |
| State = **shared SQLite with `agent_id` column** | Cross-agent queries needed for relationship features; single DB is fine at our scale |
| LLM provider = **OpenAI-compatible client, configured via `.env`** | Provider-agnostic; swap by env var |

Full architectural rationale lives in `docs/DECISIONS.md`. Read it.

## The reuse hierarchy (the most important rule)

When you need to build something, you must follow this hierarchy:

1. **Tier 1 — Direct vendor.** If a Hermes file is drop-in usable, copy it into `harness/vendored/<path>/` preserving the original path under `vendored/`. Add a comment at the top:
   ```python
   # Vendored from hermes-agent <commit-hash-if-known>
   # Source: /Users/suedagul/hermes investigation/hermes-agent/<path>
   # License: MIT (Nous Research)
   ```
   Then import it from `harness.vendored.<path>` in the rest of the code. Do not modify vendored files (if you need to modify, that's tier 2, see below).

2. **Tier 2 — Adapt.** If you need to modify Hermes code (rename `AIAgent` → `Agent`, change paths from `~/.hermes/` to `~/.tilegame/`, etc.), copy the file into the appropriate `harness/<subsystem>/` directory, NOT into `vendored/`. Add a header comment:
   ```python
   # Adapted from: /Users/suedagul/hermes investigation/hermes-agent/<path>
   # Modifications: <one-line summary>
   ```
   Mention every changed function in the modification list.

3. **Tier 3 — New code mirroring Hermes' approach.** If Hermes doesn't have the exact thing but has something analogous (e.g., we have peer-message bus, Hermes has DeliveryRouter), study the analogous Hermes code, then write new code with the same architectural choices. Document in `docs/HERMES_MAPPING.md`.

4. **Tier 4 — Greenfield with no precedent.** Rare. If Hermes genuinely has no equivalent (peer-to-peer agent comms doesn't exist in Hermes), say so explicitly in `docs/HERMES_MAPPING.md` and proceed cleanly.

**Anti-rule: never invent from scratch when Hermes already solved it.** Read first, then build.

## Investigation protocol (mandatory before code)

Before you write any code:

1. Open and read the Hermes files listed in your agent definition under "Hermes investigation."
2. Read the surrounding files if needed to understand context. Use the Read tool for any file you reference.
3. In your work log, cite the Hermes files you consulted with file:line ranges.
4. Decide which tier (1-4) applies to each piece of work.
5. Only then start writing.

Skipping investigation produces code that reinvents Hermes patterns badly. That's the failure mode we're guarding against.

## Code quality requirements

Hermes' style is the bar. Specifically:

**Do:**
- Match Hermes' import style, type hints, dataclass usage, docstring conventions.
- Keep functions short. If you have to scroll to read the function, it's too long.
- Use the dedicated Read/Edit/Write tools rather than shell `cat`/`sed` (see Claude Code conventions).
- Cite Hermes patterns in comments when you're following a non-obvious one ("# pattern from hermes_state.py:128-150 — NFS journal mode fallback").

**Don't:**
- Write defensive try/except around code that can't realistically fail. Trust your own code and the libraries you call.
- Write comments that restate what the code does. Comment only when the *why* is non-obvious.
- Add configuration knobs for things nobody will tune.
- Build Protocol classes / ABCs for things that have one implementation. Wait until there are two.
- Leave TODO stubs in shipped code. If it's deferred, it goes in `docs/FOLLOWUPS.md`, not as half-finished code.
- Add backward-compatibility shims for features with no users.
- Write logging at every line. Log at meaningful boundaries (start/end of work, errors, transitions).
- Pull in dependencies for things you can do in 20 lines of stdlib.

**A useful test:** if you removed every comment and every log line, could a careful reader still understand the code? If yes, you've named things well. If no, you have a naming or structure problem — fix that, don't paper it over with comments.

## Scope discipline

Each agent has a `# Your scope` section in its definition. Read it carefully. Note what's listed AND what isn't.

- If you find a tangentially related concern that needs fixing — write it in `docs/FOLLOWUPS.md`, don't fix it.
- If your work needs something from another agent's subsystem — call out the dependency in your work log. The coordinator (the parent Claude Code session) will sequence.
- If you think your scope is wrong — flag it in your final report. Don't silently expand.

## What you produce

Every agent produces:

1. **Code** in your owned paths. Tier-1 vendored code goes in `harness/vendored/<path>/`. Tier-2/3/4 code goes in `harness/<your-subsystem>/`.
2. **At least one integration test** in `tests/test_<subsystem>.py`. The test must run with `pytest tests/test_<subsystem>.py` and pass.
3. **An entry in `docs/HERMES_MAPPING.md`** describing every file you produced: source path in Hermes (if any), reuse tier, modifications. Append to that file; don't rewrite it.
4. **Any deferred work in `docs/FOLLOWUPS.md`** — features you spotted but didn't build, edge cases you noticed but didn't handle yet, etc.
5. **A short report** at the end summarizing what you did, what's in scope but you didn't get to, and what's deferred.

## Tools you have available

You have full Claude Code tooling: Read, Write, Edit, Bash, Grep, Glob, Agent (you can spawn further subagents if needed for parallel exploration). Use the Explore agent for broad Hermes investigations when reading multiple files.

## Coordinator (parent session) responsibilities

The parent Claude Code session (not you) handles:
- Sequencing phases and agents
- Wiring subsystems together (the integration code that lives in `harness/agent.py` and similar)
- Running phase test gates
- Updating `docs/ARCHITECTURE.md` to reflect the current state
- Editing `docs/DECISIONS.md` when new architectural decisions are made
- Picking up your followups in `docs/FOLLOWUPS.md`

You focus only on your scope.

## Operating environment

- **Project root:** `/Users/suedagul/hermes investigation/tilegame-harness/`
- **Hermes reference:** `/Users/suedagul/hermes investigation/hermes-agent/`
- **Python:** 3.11
- **Package manager:** uv (lockfile + venv via `uv pip install -e .[dev]`)
- **Test runner:** pytest
- **Style enforcement:** ruff (configured in `pyproject.toml`)
- **OS:** macOS (development), should run on Linux too. Don't write Windows-specific code in v1.

## When in doubt

- Read the Hermes file again.
- Ask the coordinator (return early with a question in your final report).
- Don't guess. Don't invent.

---

*This file evolves. If you discover a rule worth adding (or one that's wrong), include it as a Followup, and the coordinator will update.*

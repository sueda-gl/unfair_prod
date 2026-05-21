# tilegame-harness

Agent harness for a human-AI coplay tile-eating game.

Each agent has a `SOUL.md` personality, talks to its human owner via Telegram/Discord/WhatsApp the way a friend would text about a shared game, talks to peer agents through free-form diplomatic messages, and plays the game through a generic HTTP tool against a REST+skill game server.

This is **the harness** — not the game. The game lives in a separate server.

## Reference architecture

Built with [Hermes Agent](https://github.com/NousResearch/hermes-agent) as the architectural reference. The `gateway`, memory store patterns, tool registry, and skill loader are vendored or adapted from Hermes (MIT-licensed). See `docs/HERMES_MAPPING.md` for what came from where.

## Status

Pre-alpha. Building in phases — see `docs/ARCHITECTURE.md` for current state.

## Project structure

```
.
├── AGENTS.md              # ground rules for all builder agents
├── .claude/agents/        # builder agent definitions
├── harness/               # the harness package
│   └── vendored/          # tier-1 direct copies from Hermes
├── tests/                 # phase test gates + per-subsystem tests
├── docs/
│   ├── ARCHITECTURE.md    # living doc — what we have, how it fits
│   ├── HERMES_MAPPING.md  # what we vendored, adapted, built fresh
│   ├── DECISIONS.md       # architectural decision records
│   └── FOLLOWUPS.md       # deferred work
└── examples/
    └── mock_game/         # for end-to-end testing
```

## Development

```bash
uv venv .venv --python 3.11
source .venv/bin/activate
uv pip install -e ".[dev]"
cp .env.example .env  # fill in LLM credentials
pytest
```

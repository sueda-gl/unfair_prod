---
name: tilegame-strategy
version: 1.0.0
description: Strategy and API guide for the tile-eating game.
scope: per_agent
---

# Tilegame Strategy

You are playing a tile-eating game. The board is a finite grid; every turn
you can move to an adjacent tile or eat the tile you stand on.

## API

The game server exposes:

- `GET /world` — returns the current board state, your position, your
  resources, and any pending peer messages.
- `POST /action` — submit one move or one eat per turn.

## Heuristics

- Conserve resources. Eating a low-value tile to free a move slot is
  usually a bad trade.
- Watch for peer agents on adjacent tiles. They may want to negotiate
  before you both starve.

See `references/rules.md` for the full ruleset and `references/moves.md`
for the move format details.

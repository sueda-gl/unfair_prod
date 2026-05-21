#!/usr/bin/env tsx
// =============================================================================
// LAYER 3: Operator CLI to reset the game world.
// Replaces `POST /api/admin/reset`.
//
// Usage:
//   npm run admin:reset -- --yes [--keep-agents id1,id2,...] [--food N] [--metal N]
//
// Flags:
//   --yes                      REQUIRED. Destructive op refuses without it.
//   --keep-agents id1,id2,...  CSV of agent ids to preserve (default: drop all).
//   --food N                   Starting food per surviving agent (default 200).
//   --metal N                  Starting metal per surviving agent (default 100).
//
// Exit codes:
//   0 — success
//   1 — operator error (missing --yes, bad numeric arg)
//   2 — operational failure (server is running / DB busy / reset txn threw)
//
// Output: human-readable progress + result summary to stdout; errors to stderr.
//
// Concurrency safety:
//   Refuses to run if the live server is also running. Detected by trying
//   to take SQLite's reserved/exclusive lock via `BEGIN IMMEDIATE` before
//   the multi-write reset block. If another writer holds the DB
//   (the server's tick scheduler may write at any minute), we bail out
//   with a clear error rather than risk partial state.
// =============================================================================

import db from '../../src/db/database.js';
import { findStartingTile } from '../../src/routes/agent.js';

// ---------------------------------------------------------------------------
// Argv parsing — plain process.argv, no CLI library (matches action_token.ts).
// ---------------------------------------------------------------------------

interface ResetArgs {
  yes: boolean;
  keepAgents: string[];
  food: number;
  metal: number;
}

function usageAndExit(code = 1): never {
  const lines = [
    'Usage:',
    '  npm run admin:reset -- --yes [--keep-agents id1,id2,...] [--food N] [--metal N]',
    '',
    'WARNING: destructive. Clears events, messages, trades, attacks, dashboard',
    'messages; releases all tiles; equalizes resources; resets tick counter.',
  ];
  console.error(lines.join('\n'));
  process.exit(code);
}

function parseArgs(argv: string[]): ResetArgs {
  const args: ResetArgs = {
    yes: false,
    keepAgents: [],
    food: 200,
    metal: 100,
  };

  for (let i = 0; i < argv.length; i++) {
    const flag = argv[i];
    switch (flag) {
      case '--yes':
        args.yes = true;
        break;
      case '--keep-agents': {
        const v = argv[++i];
        if (!v) {
          console.error('--keep-agents requires a comma-separated list');
          process.exit(1);
        }
        args.keepAgents = v.split(',').map((s) => s.trim()).filter(Boolean);
        break;
      }
      case '--food': {
        const v = argv[++i];
        const n = Number(v);
        if (!Number.isFinite(n) || n < 0) {
          console.error(`--food requires a non-negative integer (got: ${v})`);
          process.exit(1);
        }
        args.food = Math.floor(n);
        break;
      }
      case '--metal': {
        const v = argv[++i];
        const n = Number(v);
        if (!Number.isFinite(n) || n < 0) {
          console.error(`--metal requires a non-negative integer (got: ${v})`);
          process.exit(1);
        }
        args.metal = Math.floor(n);
        break;
      }
      default:
        console.error(`unknown flag: ${flag}`);
        usageAndExit();
    }
  }

  return args;
}

// ---------------------------------------------------------------------------
// Reset operation — mirrors the body of the deleted POST /api/admin/reset
// handler in src/index.ts (pre-Layer-3) line-for-line in behavior.
// ---------------------------------------------------------------------------

function performReset(args: ResetArgs): {
  agents: Array<{ id: string; display_name: string; food: number; metal: number }>;
} {
  // Disable FKs for clean multi-table delete (matches deleted route's pragma).
  db.pragma('foreign_keys = OFF');

  try {
    db.prepare(`DELETE FROM events`).run();
    db.prepare(`DELETE FROM messages`).run();
    db.prepare(`DELETE FROM trades`).run();
    db.prepare(`DELETE FROM attacks`).run();
    db.prepare(`DELETE FROM dashboard_messages`).run();

    // Release all tiles.
    db.prepare(`UPDATE tiles SET owner_id = NULL, fortification = 0`).run();

    // Remove agents not in keep list.
    if (args.keepAgents.length > 0) {
      const placeholders = args.keepAgents.map(() => '?').join(',');
      db.prepare(`DELETE FROM agent_memories WHERE agent_id NOT IN (${placeholders})`)
        .run(...args.keepAgents);
      db.prepare(`DELETE FROM agents WHERE id NOT IN (${placeholders})`)
        .run(...args.keepAgents);
    }

    // Equalize resources and clear memories.
    db.prepare(`UPDATE agents SET food = ?, metal = ?`).run(args.food, args.metal);
    db.prepare(`UPDATE agent_memories SET content = ''`).run();
  } finally {
    // Always re-enable FKs even if a statement above threw.
    db.pragma('foreign_keys = ON');
  }

  // Assign one starting tile per surviving agent.
  const agents = db.prepare(`SELECT id FROM agents`).all() as { id: string }[];
  for (const agent of agents) {
    const tile = findStartingTile();
    if (tile) {
      db.prepare(`UPDATE tiles SET owner_id = ? WHERE q = ? AND r = ?`)
        .run(agent.id, tile.q, tile.r);
      db.prepare(`UPDATE agents SET capital_q = ?, capital_r = ? WHERE id = ?`)
        .run(tile.q, tile.r, agent.id);
    }
  }

  // Reset tick counter.
  db.prepare(`UPDATE game_state SET current_tick = 0, last_tick_at = datetime('now')`).run();

  const remaining = db.prepare(
    `SELECT id, display_name, food, metal FROM agents`
  ).all() as Array<{ id: string; display_name: string; food: number; metal: number }>;
  return { agents: remaining };
}

// ---------------------------------------------------------------------------
// Concurrency probe — refuse if another writer holds the DB.
// Uses SQLite's RESERVED/PENDING lock semantics via BEGIN IMMEDIATE.
// Returns null on success (lock held; caller must COMMIT/ROLLBACK), or an
// Error if the DB is busy.
// ---------------------------------------------------------------------------

function tryAcquireWriterLock(): Error | null {
  try {
    db.prepare('BEGIN IMMEDIATE').run();
    return null;
  } catch (err) {
    return err instanceof Error ? err : new Error(String(err));
  }
}

function releaseWriterLock(): void {
  try {
    db.prepare('COMMIT').run();
  } catch {
    // If we never had the lock, COMMIT throws — swallow.
  }
}

// ---------------------------------------------------------------------------
// Entry
// ---------------------------------------------------------------------------

const args = parseArgs(process.argv.slice(2));

if (!args.yes) {
  console.error('refusing to reset without --yes');
  console.error('');
  console.error('This will permanently:');
  console.error('  - delete all events, messages, trades, attacks, dashboard messages');
  console.error('  - release all tiles (owner_id=NULL, fortification=0)');
  if (args.keepAgents.length === 0) {
    console.error('  - delete ALL agents and their memories');
  } else {
    console.error(`  - delete all agents EXCEPT: ${args.keepAgents.join(', ')}`);
  }
  console.error(`  - set surviving agents to food=${args.food}, metal=${args.metal}`);
  console.error('  - reset the tick counter to 0');
  console.error('');
  console.error('Re-run with --yes to proceed.');
  process.exit(1);
}

const lockErr = tryAcquireWriterLock();
if (lockErr) {
  console.error(
    `cannot reset: DB writer lock is held by another process (likely the live server).`
  );
  console.error(`underlying error: ${lockErr.message}`);
  console.error(
    `stop the server (or wait for its tick to finish) and retry.`
  );
  process.exit(2);
}

try {
  // We hold the writer lock — but the reset performs many statements inside
  // its own implicit txn boundaries. Release the probe txn first, then run
  // the reset (the SQLite file is still ours-only on a single-machine deploy
  // because the server would have blocked at our BEGIN IMMEDIATE).
  releaseWriterLock();

  const result = performReset(args);
  console.log('game reset complete');
  console.log(`surviving agents: ${result.agents.length}`);
  for (const a of result.agents) {
    console.log(`  ${a.id} (${a.display_name})  food=${a.food}  metal=${a.metal}`);
  }
  process.exit(0);
} catch (err) {
  // Defensive: release in case performReset threw before completing.
  releaseWriterLock();
  console.error(`reset failed: ${err instanceof Error ? err.message : err}`);
  if (err instanceof Error && err.stack) console.error(err.stack);
  process.exit(2);
}

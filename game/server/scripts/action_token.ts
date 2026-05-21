#!/usr/bin/env tsx
// =============================================================================
// LAYER 2: Operator CLI for action tokens (contract §7).
//
// Usage:
//   npm run action-token mint <agent_id> [--description "..."]
//   npm run action-token list <agent_id>
//   npm run action-token revoke <agent_id> <token_id>
//
// Notes:
//   - `mint` prints the plaintext exactly once. The operator must save it
//     immediately; it's never recoverable from the DB.
//   - `list` never prints the token_hash and never prints anything
//     resembling the plaintext.
//   - `revoke` flips `revoked=1`; rows are never deleted (audit trail).
// =============================================================================

import { ActionTokenStore } from '../src/auth/action_tokens.js';
import db from '../src/db/database.js';

const store = new ActionTokenStore(db);

function usageAndExit(code = 2): never {
  const lines = [
    'Usage:',
    '  npm run action-token mint <agent_id> [--description "..."]',
    '  npm run action-token list <agent_id>',
    '  npm run action-token revoke <agent_id> <token_id>',
  ];
  console.error(lines.join('\n'));
  process.exit(code);
}

function parseDescription(args: string[]): string | null {
  const idx = args.indexOf('--description');
  if (idx === -1 || idx + 1 >= args.length) return null;
  return args[idx + 1] ?? null;
}

// ---------------------------------------------------------------------------
// Subcommands
// ---------------------------------------------------------------------------

function cmdMint(args: string[]): void {
  const agent_id = args[0];
  if (!agent_id) usageAndExit();
  const description = parseDescription(args.slice(1));
  const { plaintext, token } = store.mint(agent_id, description);

  // Banner format follows contract §7.1. Plaintext on its own line so the
  // operator can copy cleanly. STDERR for the human banner, STDOUT for
  // the plaintext is tempting but the contract shows everything together —
  // keep all output on STDOUT for clean piping into clipboard tools.
  const banner = [
    `✓ minted action token for ${agent_id}`,
    `  token_id: ${token.token_id}    (handle for revocation)`,
    '',
    '  ╭─ SAVE THIS NOW — it won\'t be shown again ──────────────────────────────╮',
    `  │ ${plaintext}`,
    '  ╰─────────────────────────────────────────────────────────────╯',
    '',
    '  Next step: copy the token above into the harness\'s game-tokens store:',
    `    python scripts/add_game_token.py ${agent_id} "<paste>"`,
  ];
  console.log(banner.join('\n'));
}

function cmdList(args: string[]): void {
  const agent_id = args[0];
  if (!agent_id) usageAndExit();
  const rows = store.listAll(agent_id);
  if (rows.length === 0) {
    console.log(`no tokens for ${agent_id}`);
    return;
  }
  // Table format per contract §7.2.
  const header = ['token_id', 'created_at', 'description', 'status'];
  const data = rows.map((t) => [
    t.token_id,
    t.created_at,
    t.description ?? '',
    t.revoked ? `revoked at ${t.revoked_at ?? '?'}` : 'active',
  ]);

  // Compute column widths from header + data.
  const widths = header.map((h, i) =>
    Math.max(h.length, ...data.map((r) => r[i].length)),
  );
  const fmt = (cols: string[]) =>
    cols.map((c, i) => c.padEnd(widths[i])).join('  ');

  console.log(fmt(header));
  for (const row of data) console.log(fmt(row));
}

function cmdRevoke(args: string[]): void {
  const agent_id = args[0];
  const token_id = args[1];
  if (!agent_id || !token_id) usageAndExit();
  const changed = store.revoke(agent_id, token_id);
  if (changed) {
    console.log(`✓ revoked ${agent_id}/${token_id}`);
    process.exit(0);
  } else {
    console.error(`no matching active token for ${agent_id}/${token_id}`);
    process.exit(1);
  }
}

// ---------------------------------------------------------------------------
// Entry
// ---------------------------------------------------------------------------

const [verb, ...rest] = process.argv.slice(2);
switch (verb) {
  case 'mint':
    cmdMint(rest);
    break;
  case 'list':
    cmdList(rest);
    break;
  case 'revoke':
    cmdRevoke(rest);
    break;
  default:
    usageAndExit();
}

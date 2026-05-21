// =============================================================================
// LAYER 2: Per-agent action token store + verifier
// =============================================================================
//
// Implements the game-side half of the Layer 2 contract (see
// `tilegame-harness/docs/security/LAYER2-CONTRACT.md`, sections 2-5).
//
// - Token format: `agt_<agent_id>_<43-char-base64url>`
//   (43 chars = base64url-no-pad of 32 random bytes; see contract §2).
// - Storage: `action_tokens` table in clawquest.db, hashed at rest as
//   `sha256:<hex>` (contract §3, §4). Plaintext NEVER persisted.
// - Verification: constant-time compare via `crypto.timingSafeEqual`,
//   walks the full active-token list (no short-circuit) for the agent.
//   The URL agent_id is authoritative — the token's embedded agent_id is
//   for attribution only (contract §5).
//
// Ideas ported from `harness/loop/webhook_tokens.py` (Python). TypeScript +
// better-sqlite3 patterns differ; this is not a line-for-line copy.

import crypto from 'crypto';
import type { Database as DatabaseType } from 'better-sqlite3';

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

const TOKEN_PREFIX = 'agt_';
const HASH_PREFIX = 'sha256:';
const TOKEN_ID_LEN = 8;        // contract §2: token_id = first 8 chars of suffix
const RANDOM_BYTES_LEN = 32;   // 32 bytes → 43 base64url chars (no padding)

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export interface ActionTokenRow {
  id: number;
  agent_id: string;
  token_id: string;
  token_hash: string;
  created_at: string;
  description: string | null;
  revoked: number;          // SQLite stores 0/1; we expose `revoked` boolean via helper
  revoked_at: string | null;
}

export interface ActionToken {
  agent_id: string;
  token_id: string;
  token_hash: string;       // "sha256:<hex>" form
  created_at: string;
  description: string | null;
  revoked: boolean;
  revoked_at: string | null;
}

export interface MintResult {
  plaintext: string;        // Only chance to see the secret — caller must surface it
  token: ActionToken;       // The stored entry (no plaintext)
}

// ---------------------------------------------------------------------------
// Pure helpers (exported so tests can exercise them directly)
// ---------------------------------------------------------------------------

/** SHA-256 hex of utf-8 bytes, with the standard `sha256:` prefix. */
export function hashToken(plaintext: string): string {
  return HASH_PREFIX + crypto.createHash('sha256').update(plaintext, 'utf8').digest('hex');
}

/** ISO-8601 UTC, e.g. `2026-05-20T18:00:00.000Z`. */
function nowIso(): string {
  return new Date().toISOString();
}

/** Generate the 43-char base64url-no-pad random suffix used in `agt_<id>_<suffix>`. */
function randomSuffix(): string {
  // base64url is in Node 16+; no padding to match `secrets.token_urlsafe(32)` length.
  return crypto.randomBytes(RANDOM_BYTES_LEN).toString('base64url');
}

/** Map the raw SQLite row (revoked as 0/1) to a friendlier object (revoked boolean). */
function rowToToken(row: ActionTokenRow): ActionToken {
  return {
    agent_id: row.agent_id,
    token_id: row.token_id,
    token_hash: row.token_hash,
    created_at: row.created_at,
    description: row.description,
    revoked: row.revoked === 1,
    revoked_at: row.revoked_at,
  };
}

// ---------------------------------------------------------------------------
// Store
// ---------------------------------------------------------------------------

export class ActionTokenStore {
  private db: DatabaseType;

  constructor(db: DatabaseType) {
    this.db = db;
  }

  // -------------------------------------------------------------------
  // Lookups
  // -------------------------------------------------------------------

  /** Every row, including revoked ones. Newest first. */
  listAll(agent_id?: string): ActionToken[] {
    const rows = agent_id
      ? (this.db.prepare(
          'SELECT * FROM action_tokens WHERE agent_id = ? ORDER BY created_at DESC'
        ).all(agent_id) as ActionTokenRow[])
      : (this.db.prepare(
          'SELECT * FROM action_tokens ORDER BY created_at DESC'
        ).all() as ActionTokenRow[]);
    return rows.map(rowToToken);
  }

  /** Non-revoked tokens (optionally filtered by agent). Newest first. */
  listActive(agent_id?: string): ActionToken[] {
    const rows = agent_id
      ? (this.db.prepare(
          'SELECT * FROM action_tokens WHERE agent_id = ? AND revoked = 0 ORDER BY created_at DESC'
        ).all(agent_id) as ActionTokenRow[])
      : (this.db.prepare(
          'SELECT * FROM action_tokens WHERE revoked = 0 ORDER BY created_at DESC'
        ).all() as ActionTokenRow[]);
    return rows.map(rowToToken);
  }

  // -------------------------------------------------------------------
  // Verification — the hot path
  // -------------------------------------------------------------------

  /**
   * Return true iff `presented` matches some active token for `url_agent_id`.
   *
   * Critical: `url_agent_id` MUST come from the URL `:id` parameter, NOT
   * from the token payload (contract §5). The token's embedded agent_id
   * is purely for attribution.
   *
   * Constant-time compare via `crypto.timingSafeEqual`. Walks the FULL
   * active list even on match — do not short-circuit.
   */
  verify(presented: string, url_agent_id: string): boolean {
    if (!presented || !url_agent_id) return false;
    const candidate = hashToken(presented);
    const candidateBuf = Buffer.from(candidate, 'utf8');

    let matched = false;
    const active = this.listActive(url_agent_id);
    for (const token of active) {
      const rowBuf = Buffer.from(token.token_hash, 'utf8');
      // timingSafeEqual throws on length mismatch — guard explicitly so a
      // single rogue row can't poison the loop. All canonical
      // sha256:<hex> strings are the same length (7 + 64 = 71), so a
      // mismatch here means data corruption — treat as a non-match.
      if (rowBuf.length !== candidateBuf.length) continue;
      // OR-into-result avoids short-circuit; timingSafeEqual is constant
      // time itself. Iteration cost is bounded by the active-token count
      // (typically 1-2 per agent).
      matched = crypto.timingSafeEqual(candidateBuf, rowBuf) || matched;
    }
    return matched;
  }

  // -------------------------------------------------------------------
  // Mutations
  // -------------------------------------------------------------------

  /**
   * Mint a fresh token for `agent_id`. The returned plaintext is the
   * ONLY chance to see the secret — store only the hash.
   */
  mint(agent_id: string, description?: string | null): MintResult {
    if (!agent_id) throw new Error('agent_id is required');

    const suffix = randomSuffix();
    const plaintext = `${TOKEN_PREFIX}${agent_id}_${suffix}`;
    const token_id = suffix.slice(0, TOKEN_ID_LEN);
    const created_at = nowIso();
    const token_hash = hashToken(plaintext);

    this.db.prepare(`
      INSERT INTO action_tokens (agent_id, token_id, token_hash, created_at, description, revoked)
      VALUES (?, ?, ?, ?, ?, 0)
    `).run(agent_id, token_id, token_hash, created_at, description ?? null);

    return {
      plaintext,
      token: {
        agent_id,
        token_id,
        token_hash,
        created_at,
        description: description ?? null,
        revoked: false,
        revoked_at: null,
      },
    };
  }

  /**
   * Mark a specific (agent_id, token_id) pair as revoked. Returns true
   * iff a row was actually changed (matched + was previously active).
   *
   * Rows are NEVER deleted — kept for audit (contract §3).
   */
  revoke(agent_id: string, token_id: string): boolean {
    if (!agent_id || !token_id) return false;
    const revoked_at = nowIso();
    const result = this.db.prepare(`
      UPDATE action_tokens
         SET revoked = 1, revoked_at = ?
       WHERE agent_id = ? AND token_id = ? AND revoked = 0
    `).run(revoked_at, agent_id, token_id);
    return result.changes > 0;
  }
}

// ---------------------------------------------------------------------------
// Module-level singleton bound to the production DB.
//
// Defer the import so tests can construct stores against an in-memory DB
// without touching the file-backed module.
// ---------------------------------------------------------------------------

let _defaultStore: ActionTokenStore | null = null;

export async function getDefaultStore(): Promise<ActionTokenStore> {
  if (_defaultStore === null) {
    // Lazy import; importing `db/database.js` at module top-level would
    // open clawquest.db even when tests don't need it.
    const { default: db } = await import('../db/database.js');
    _defaultStore = new ActionTokenStore(db);
  }
  return _defaultStore;
}

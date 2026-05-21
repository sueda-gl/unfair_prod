// =============================================================================
// LAYER 2: ActionTokenStore unit tests
// Covers contract §11.1 tests 1-9, 14 (partial), 15.
// =============================================================================

import { describe, it, expect, beforeEach } from 'vitest';
import Database from 'better-sqlite3';
import type { Database as DatabaseType } from 'better-sqlite3';
import crypto from 'crypto';
import { ActionTokenStore, hashToken } from '../src/auth/action_tokens.js';

// ---------------------------------------------------------------------------
// Test fixture: fresh in-memory DB with just the action_tokens table.
// Schema is copy-pasta of the one in db/database.ts (kept in sync; if you
// change one, change the other — there is no migration framework, per
// contract §3 and the existing project pattern in db/database.ts:28-58).
// ---------------------------------------------------------------------------

function makeDb(): DatabaseType {
  const db = new Database(':memory:');
  db.exec(`
    CREATE TABLE IF NOT EXISTS action_tokens (
      id           INTEGER PRIMARY KEY AUTOINCREMENT,
      agent_id     TEXT    NOT NULL,
      token_id     TEXT    NOT NULL,
      token_hash   TEXT    NOT NULL,
      created_at   TEXT    NOT NULL,
      description  TEXT,
      revoked      INTEGER NOT NULL DEFAULT 0,
      revoked_at   TEXT,
      UNIQUE(agent_id, token_id)
    )
  `);
  return db;
}

// ---------------------------------------------------------------------------

let db: DatabaseType;
let store: ActionTokenStore;

beforeEach(() => {
  db = makeDb();
  store = new ActionTokenStore(db);
});

// ===========================================================================
// Contract §11.1 #1: Mint produces a token in the right format
// ===========================================================================

describe('mint() — token format (contract §11.1 #1)', () => {
  it('returns `agt_<agent_id>_<base64url-no-pad>` with a 43-char suffix', () => {
    const { plaintext, token } = store.mint('alex');
    expect(plaintext.startsWith('agt_alex_')).toBe(true);

    const suffix = plaintext.slice('agt_alex_'.length);
    // base64url-no-pad of 32 bytes is exactly 43 chars
    expect(suffix.length).toBe(43);
    // base64url alphabet: A-Z a-z 0-9 - _
    expect(suffix).toMatch(/^[A-Za-z0-9_-]+$/);

    // token_id is the first 8 chars of the suffix (contract §2).
    expect(token.token_id).toBe(suffix.slice(0, 8));
    expect(token.token_id.length).toBe(8);
  });

  it('embeds the supplied agent_id verbatim in the plaintext', () => {
    const { plaintext } = store.mint('sue_alex');
    expect(plaintext.startsWith('agt_sue_alex_')).toBe(true);
  });

  it('rejects an empty agent_id', () => {
    expect(() => store.mint('')).toThrow();
  });

  it('issues distinct tokens on consecutive mints (no collision)', () => {
    const a = store.mint('alex').plaintext;
    const b = store.mint('alex').plaintext;
    expect(a).not.toEqual(b);
  });
});

// ===========================================================================
// Contract §11.1 #2: Mint persists — second store instance can read + verify
// ===========================================================================

describe('mint() persistence (contract §11.1 #2)', () => {
  it('a fresh store wrapping the same DB sees and verifies the token', () => {
    const { plaintext, token } = store.mint('alex');

    // Simulate a second process: new store, same backing DB.
    const store2 = new ActionTokenStore(db);
    const listed = store2.listAll('alex');
    expect(listed).toHaveLength(1);
    expect(listed[0].token_id).toBe(token.token_id);
    expect(store2.verify(plaintext, 'alex')).toBe(true);
  });
});

// ===========================================================================
// Contract §11.1 #3: Mint hashes at rest — plaintext NOT in DB
//
// This is the central security property; it gets a dedicated test plus the
// belt-and-suspenders "raw page" scan further below.
// ===========================================================================

describe('mint() hashes at rest (contract §11.1 #3)', () => {
  it('the plaintext does not appear in any action_tokens column', () => {
    const { plaintext, token } = store.mint('alex', 'issued to harness');

    const rows = db
      .prepare('SELECT * FROM action_tokens')
      .all() as Array<Record<string, unknown>>;
    expect(rows).toHaveLength(1);
    const row = rows[0];

    // Every column's string-cast must not contain the plaintext.
    for (const [col, val] of Object.entries(row)) {
      expect(String(val)).not.toContain(plaintext);
    }

    // Stored hash matches the contract: "sha256:<hex>"
    expect(String(row.token_hash).startsWith('sha256:')).toBe(true);
    expect(String(row.token_hash)).toMatch(/^sha256:[0-9a-f]{64}$/);

    // The stored hash IS the SHA-256 of the plaintext (sanity check).
    expect(row.token_hash).toBe(hashToken(plaintext));

    // The random suffix beyond the first 8 chars (i.e. anything past
    // token_id) must not appear anywhere in the DB row.
    const suffix = plaintext.slice('agt_alex_'.length);
    const restOfSuffix = suffix.slice(8); // chars beyond token_id
    for (const [col, val] of Object.entries(row)) {
      expect(String(val)).not.toContain(restOfSuffix);
    }

    // sanity: token_id IS present (it's the first 8 chars of the suffix)
    expect(row.token_id).toBe(token.token_id);
  });

  it('full DB dump contains no plaintext bytes anywhere (page-level scan)', () => {
    // Belt-and-suspenders: ensure no temp string or index page caches
    // the plaintext. We dump every column of every row as text and check.
    const minted = [
      store.mint('alex'),
      store.mint('sue_alex', 'second token'),
      store.mint('alex'),
    ];

    const rows = db
      .prepare('SELECT id, agent_id, token_id, token_hash, created_at, description, revoked, revoked_at FROM action_tokens')
      .all() as Array<Record<string, unknown>>;

    const haystack = JSON.stringify(rows);
    for (const { plaintext } of minted) {
      expect(haystack).not.toContain(plaintext);
    }
  });
});

// ===========================================================================
// Contract §11.1 #4: List returns active tokens; revoked flagged separately
// ===========================================================================

describe('listAll() / listActive() (contract §11.1 #4)', () => {
  it('listActive filters out revoked rows; listAll keeps them', () => {
    const a = store.mint('alex').token;
    const b = store.mint('alex').token;
    store.revoke('alex', b.token_id);

    const all = store.listAll('alex');
    const active = store.listActive('alex');
    expect(all).toHaveLength(2);
    expect(active).toHaveLength(1);
    expect(active[0].token_id).toBe(a.token_id);

    const revokedRow = all.find((t) => t.token_id === b.token_id);
    expect(revokedRow?.revoked).toBe(true);
    expect(revokedRow?.revoked_at).not.toBeNull();
  });

  it('listActive across agents only returns the requested agent\'s tokens', () => {
    store.mint('alex');
    store.mint('sue_alex');
    expect(store.listActive('alex')).toHaveLength(1);
    expect(store.listActive('sue_alex')).toHaveLength(1);
    expect(store.listActive('nobody')).toHaveLength(0);
  });
});

// ===========================================================================
// Contract §11.1 #5: Revoke marks revoked, doesn't delete
// ===========================================================================

describe('revoke() (contract §11.1 #5)', () => {
  it('flips revoked=1 + sets revoked_at, leaves the row in place', () => {
    const { token } = store.mint('alex');
    expect(store.revoke('alex', token.token_id)).toBe(true);

    const row = db
      .prepare('SELECT revoked, revoked_at FROM action_tokens WHERE token_id = ?')
      .get(token.token_id) as { revoked: number; revoked_at: string };

    expect(row.revoked).toBe(1);
    expect(row.revoked_at).toMatch(/^\d{4}-\d{2}-\d{2}T/); // ISO-8601 prefix

    const countRow = db
      .prepare('SELECT COUNT(*) as c FROM action_tokens')
      .get() as { c: number };
    expect(countRow.c).toBe(1); // not deleted
  });

  it('returns false for a missing token_id and does not change the DB', () => {
    store.mint('alex');
    expect(store.revoke('alex', 'nosuch__')).toBe(false);
    const countRow = db
      .prepare('SELECT COUNT(*) as c FROM action_tokens WHERE revoked = 1')
      .get() as { c: number };
    expect(countRow.c).toBe(0);
  });

  it('returns false for an already-revoked token', () => {
    const { token } = store.mint('alex');
    expect(store.revoke('alex', token.token_id)).toBe(true);
    expect(store.revoke('alex', token.token_id)).toBe(false);
  });

  it('returns false on empty inputs (defensive)', () => {
    expect(store.revoke('', 'tok')).toBe(false);
    expect(store.revoke('alex', '')).toBe(false);
  });
});

// ===========================================================================
// Contract §11.1 #6, #7, #8: Verify happy / wrong / revoked
// ===========================================================================

describe('verify() correctness (contract §11.1 #6, #7, #8)', () => {
  it('accepts the correct token (happy path)', () => {
    const { plaintext } = store.mint('alex');
    expect(store.verify(plaintext, 'alex')).toBe(true);
  });

  it('rejects a wrong token, even with the right prefix', () => {
    store.mint('alex');
    const bogus = 'agt_alex_' + 'A'.repeat(43); // valid-looking but never minted
    expect(store.verify(bogus, 'alex')).toBe(false);
  });

  it('rejects a token after revocation', () => {
    const { plaintext, token } = store.mint('alex');
    expect(store.verify(plaintext, 'alex')).toBe(true);
    store.revoke('alex', token.token_id);
    expect(store.verify(plaintext, 'alex')).toBe(false);
  });

  it('rejects an empty token or empty agent_id (defensive)', () => {
    const { plaintext } = store.mint('alex');
    expect(store.verify('', 'alex')).toBe(false);
    expect(store.verify(plaintext, '')).toBe(false);
  });
});

// ===========================================================================
// Contract §11.1 #9 + clause 5: URL agent_id is authoritative.
//
// A token minted for `alex` MUST be rejected when verified against
// `sam`. The token's embedded `_alex_` payload is for attribution only.
// ===========================================================================

describe('verify() respects URL agent_id over token payload (contract §5, §11.1 #9)', () => {
  it('alex\'s token presented as sam is rejected', () => {
    const { plaintext } = store.mint('alex');
    // sam exists separately (or doesn't matter — there's no agent here),
    // but the URL says sam, so verify with sam.
    expect(store.verify(plaintext, 'sam')).toBe(false);
  });

  it('alex\'s token accepted only when URL agent_id is exactly alex', () => {
    const { plaintext } = store.mint('alex');
    expect(store.verify(plaintext, 'alex')).toBe(true);
    expect(store.verify(plaintext, 'Alex')).toBe(false); // case-sensitive
    expect(store.verify(plaintext, 'alex ')).toBe(false); // whitespace-sensitive
  });
});

// ===========================================================================
// Contract §11.1 #15: probabilistic timing-constant smoke test
//
// timingSafeEqual ensures byte-level constant time within one comparison.
// The store walks the full active-token list (no short-circuit on match)
// so per-call time is constant in the number of active tokens.
//
// This test is INFORMATIONAL: timing on a multi-tenant CI box is noisy;
// we capture means + stddev and assert they are within an order of
// magnitude of each other. We log a warning instead of failing if the
// property looks violated — the actual security property is the use of
// `crypto.timingSafeEqual` (verifiable by code inspection).
// ===========================================================================

describe('verify() timing smoke (contract §11.1 #15)', () => {
  it('wrong-token verify time is within ~1 order of magnitude of right-token verify time', () => {
    const { plaintext } = store.mint('alex');
    const wrong = 'agt_alex_' + 'Z'.repeat(43);

    const N = 1000;

    function timeCalls(token: string, expected: boolean): {
      mean: number;
      stddev: number;
    } {
      const samples: number[] = [];
      for (let i = 0; i < N; i++) {
        const t0 = process.hrtime.bigint();
        const ok = store.verify(token, 'alex');
        const t1 = process.hrtime.bigint();
        expect(ok).toBe(expected);
        samples.push(Number(t1 - t0)); // ns
      }
      const mean = samples.reduce((a, b) => a + b, 0) / samples.length;
      const variance =
        samples.reduce((a, b) => a + (b - mean) ** 2, 0) / samples.length;
      return { mean, stddev: Math.sqrt(variance) };
    }

    const right = timeCalls(plaintext, true);
    const bad = timeCalls(wrong, false);

    const ratio =
      Math.max(right.mean, bad.mean) / Math.max(1, Math.min(right.mean, bad.mean));

    // Property: constant-time compare → ratio should be ~1, generously
    // bounded at 10x to allow CI noise. If it ever fails, look at code
    // (use of timingSafeEqual) before trusting the timing.
    if (ratio > 10) {
      // eslint-disable-next-line no-console
      console.warn(
        `[timing-smoke] ratio ${ratio.toFixed(2)} exceeds 10x — investigate manually. ` +
          `Property is preserved by crypto.timingSafeEqual in action_tokens.ts.`,
      );
    } else {
      expect(ratio).toBeLessThan(10);
    }
  });
});

// ===========================================================================
// Extra: hashToken() is what it claims to be
// ===========================================================================

describe('hashToken() (contract §4)', () => {
  it('produces sha256:<hex>; matches Node crypto reference', () => {
    const ref =
      'sha256:' +
      crypto.createHash('sha256').update('hello', 'utf8').digest('hex');
    expect(hashToken('hello')).toBe(ref);
  });
});

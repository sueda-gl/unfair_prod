// =============================================================================
// LAYER 2: Middleware HTTP tests
// Covers contract §11.1 tests 10-14, 16, 17.
// =============================================================================

import { describe, it, expect, beforeEach } from 'vitest';
import express, { Request, Response } from 'express';
import request from 'supertest';
import Database from 'better-sqlite3';
import type { Database as DatabaseType } from 'better-sqlite3';
import fs from 'fs';
import path from 'path';
import { fileURLToPath } from 'url';
import {
  ActionTokenStore,
} from '../src/auth/action_tokens.js';
import {
  makeActionTokenMiddleware,
  extractBearerToken,
  FORBIDDEN_BODY,
} from '../src/auth/middleware.js';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

// ---------------------------------------------------------------------------
// Test fixtures
// ---------------------------------------------------------------------------

function makeDb(): DatabaseType {
  const db = new Database(':memory:');
  // Minimal schema needed by the middleware: action_tokens + agents (for the
  // agent-existence check, contract §6).
  db.exec(`
    CREATE TABLE IF NOT EXISTS agents (
      id TEXT PRIMARY KEY,
      display_name TEXT
    )
  `);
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

function makeApp(db: DatabaseType, store: ActionTokenStore) {
  const app = express();
  app.use(express.json());

  // Mirror the exact endpoint shape contract §6 protects. Mount paths are
  // the same shape as the real `/api/agent/:id/*` and `/api/action/:id/*`
  // — middleware uses `req.params.id`, which is what matters here.
  const mw = makeActionTokenMiddleware(db, store);
  const handler = (label: string) => (req: Request, res: Response) =>
    res.json({ ok: true, label, agent: req.params.id });

  app.get('/api/agent/:id/world', mw, handler('world'));
  app.get('/api/agent/:id/messages', mw, handler('messages'));
  app.post('/api/action/:id/action', mw, handler('action'));
  app.post('/api/action/:id/memory', mw, handler('memory'));
  app.post('/api/action/:id/strategy', mw, handler('strategy'));
  app.post('/api/action/:id/messages/read', mw, handler('messages_read'));

  // Public/no-auth endpoints (contract §6 negative list).
  app.get('/api/health', (_req, res) => res.json({ status: 'ok' }));
  app.get('/api/map', (_req, res) => res.json([]));
  app.get('/api/map/stats', (_req, res) => res.json({ ok: true }));
  app.get('/skill.md', (_req, res) => res.type('text/markdown').send('# skill'));
  app.get('/heartbeat.md', (_req, res) => res.type('text/markdown').send('# hb'));

  return app;
}

function seedAgent(db: DatabaseType, agent_id: string) {
  db.prepare('INSERT OR IGNORE INTO agents (id, display_name) VALUES (?, ?)').run(
    agent_id,
    agent_id,
  );
}

// All routes from contract §6 that the test apps above install.
const PROTECTED_ROUTES = [
  { method: 'get', path: (id: string) => `/api/agent/${id}/world` },
  { method: 'get', path: (id: string) => `/api/agent/${id}/messages` },
  { method: 'post', path: (id: string) => `/api/action/${id}/action` },
  { method: 'post', path: (id: string) => `/api/action/${id}/memory` },
  { method: 'post', path: (id: string) => `/api/action/${id}/strategy` },
  { method: 'post', path: (id: string) => `/api/action/${id}/messages/read` },
] as const;

const PUBLIC_ROUTES = [
  { method: 'get', path: '/api/health' },
  { method: 'get', path: '/api/map' },
  { method: 'get', path: '/api/map/stats' },
  { method: 'get', path: '/skill.md' },
  { method: 'get', path: '/heartbeat.md' },
] as const;

// ---------------------------------------------------------------------------

let db: DatabaseType;
let store: ActionTokenStore;
let app: express.Express;

beforeEach(() => {
  db = makeDb();
  store = new ActionTokenStore(db);
  seedAgent(db, 'alex');
  seedAgent(db, 'sam');
  app = makeApp(db, store);
});

// ===========================================================================
// Helper: assert that a response is the canonical 403 (contract §6).
// ===========================================================================

function assertForbidden(res: { status: number; body: unknown; text: string }) {
  expect(res.status).toBe(403);
  expect(res.body).toEqual(FORBIDDEN_BODY);
  // Byte-identical body (contract §11.1 #14).
  expect(res.text).toBe(JSON.stringify(FORBIDDEN_BODY));
}

// ===========================================================================
// Contract §11.1 #10: missing Authorization → 403 {"error":"forbidden"}
// ===========================================================================

describe('middleware: missing Authorization (contract §11.1 #10)', () => {
  it('returns canonical 403 when no Authorization header is sent', async () => {
    const res = await request(app).get('/api/agent/alex/world');
    assertForbidden(res);
  });
});

// ===========================================================================
// Contract §11.1 #11: malformed Authorization → 403
// ===========================================================================

describe('middleware: malformed Authorization (contract §11.1 #11)', () => {
  it('rejects when header is not Bearer scheme', async () => {
    const res = await request(app)
      .get('/api/agent/alex/world')
      .set('Authorization', 'Basic dXNlcjpwYXNz');
    assertForbidden(res);
  });

  it('rejects when Bearer token is empty', async () => {
    const res = await request(app)
      .get('/api/agent/alex/world')
      .set('Authorization', 'Bearer ');
    assertForbidden(res);
  });

  it('rejects when Bearer token lacks the agt_ prefix', async () => {
    const res = await request(app)
      .get('/api/agent/alex/world')
      .set('Authorization', 'Bearer wht_alex_anything');
    assertForbidden(res);
  });

  it('rejects when scheme casing is wrong (header is case-insensitive but value is exact-prefix Bearer)', async () => {
    const res = await request(app)
      .get('/api/agent/alex/world')
      .set('Authorization', 'bearer agt_alex_aaaaa');
    assertForbidden(res);
  });
});

// ===========================================================================
// Contract §11.1 #12 + clause 5: token for wrong agent → 403
// ===========================================================================

describe('middleware: URL agent_id authoritative (contract §11.1 #12, §5)', () => {
  it("alex's token presented at /api/agent/sam/world is rejected with canonical 403", async () => {
    const { plaintext } = store.mint('alex');
    const res = await request(app)
      .get('/api/agent/sam/world')
      .set('Authorization', `Bearer ${plaintext}`);
    assertForbidden(res);
  });

  it('and the same token at /api/action/sam/action is also rejected', async () => {
    const { plaintext } = store.mint('alex');
    const res = await request(app)
      .post('/api/action/sam/action')
      .set('Authorization', `Bearer ${plaintext}`)
      .send({ action: { type: 'wait' } });
    assertForbidden(res);
  });
});

// ===========================================================================
// Contract §11.1 #13: valid token → request proceeds
// ===========================================================================

describe('middleware: valid token (contract §11.1 #13)', () => {
  it('passes through to the handler with a valid token', async () => {
    const { plaintext } = store.mint('alex');
    const res = await request(app)
      .get('/api/agent/alex/world')
      .set('Authorization', `Bearer ${plaintext}`);
    expect(res.status).toBe(200);
    expect(res.body).toEqual({ ok: true, label: 'world', agent: 'alex' });
  });

  it('passes through on every protected route', async () => {
    const { plaintext } = store.mint('alex');
    const calls = [
      () =>
        request(app)
          .get('/api/agent/alex/world')
          .set('Authorization', `Bearer ${plaintext}`),
      () =>
        request(app)
          .post('/api/action/alex/action')
          .set('Authorization', `Bearer ${plaintext}`)
          .send({}),
      () =>
        request(app)
          .post('/api/action/alex/memory')
          .set('Authorization', `Bearer ${plaintext}`)
          .send({}),
      () =>
        request(app)
          .post('/api/action/alex/strategy')
          .set('Authorization', `Bearer ${plaintext}`)
          .send({}),
      () =>
        request(app)
          .post('/api/action/alex/messages/read')
          .set('Authorization', `Bearer ${plaintext}`)
          .send({}),
    ];
    for (const call of calls) {
      const res = await call();
      expect(res.status).toBe(200);
    }
  });

  it('rejects after the token is revoked', async () => {
    const { plaintext, token } = store.mint('alex');
    expect(
      (
        await request(app)
          .get('/api/agent/alex/world')
          .set('Authorization', `Bearer ${plaintext}`)
      ).status,
    ).toBe(200);
    store.revoke('alex', token.token_id);
    const after = await request(app)
      .get('/api/agent/alex/world')
      .set('Authorization', `Bearer ${plaintext}`);
    assertForbidden(after);
  });
});

// ===========================================================================
// Contract §11.1 #14: "agent doesn't exist" → byte-identical 403 body
// ===========================================================================

describe('middleware: identical 403 across failure modes (contract §11.1 #14)', () => {
  it("'agent doesn't exist' response is byte-identical to 'wrong token'", async () => {
    const { plaintext } = store.mint('alex');

    // (a) missing agent in DB: no `nobody` row
    const r1 = await request(app)
      .get('/api/agent/nobody/world')
      .set('Authorization', `Bearer ${plaintext}`);
    assertForbidden(r1);

    // (b) wrong token presented for an existing agent
    const r2 = await request(app)
      .get('/api/agent/alex/world')
      .set('Authorization', 'Bearer agt_alex_' + 'Z'.repeat(43));
    assertForbidden(r2);

    // (c) no Authorization header at all
    const r3 = await request(app).get('/api/agent/alex/world');
    assertForbidden(r3);

    // (d) malformed scheme
    const r4 = await request(app)
      .get('/api/agent/alex/world')
      .set('Authorization', 'Token whatever');
    assertForbidden(r4);

    // All four bodies are byte-identical (contract §11.1 #14).
    expect(r1.text).toBe(r2.text);
    expect(r2.text).toBe(r3.text);
    expect(r3.text).toBe(r4.text);

    // ...and content-type matches.
    for (const r of [r1, r2, r3, r4]) {
      expect(r.headers['content-type']).toContain('application/json');
    }
  });
});

// ===========================================================================
// Contract §11.1 #16: all listed `:id` endpoints reject unauthenticated
// (parameterized walk).
//
// We exercise both the middleware-mounted test app (proves middleware
// behaviour on these exact route shapes) AND the on-disk source files
// (proves the real route files install the middleware).
// ===========================================================================

describe('middleware: every protected endpoint rejects without a token (contract §11.1 #16)', () => {
  for (const route of PROTECTED_ROUTES) {
    it(`${route.method.toUpperCase()} ${route.path('alex')} → 403`, async () => {
      const r = await (request(app) as any)[route.method](route.path('alex'));
      assertForbidden(r);
    });
  }

  // Structural check: verify the on-disk route source files install the
  // middleware on the contract-listed routes. This catches a regression
  // where someone deletes the `router.use(mw)` line.
  it('actions.ts source installs the middleware router-wide', () => {
    const src = fs.readFileSync(
      path.resolve(__dirname, '../src/routes/actions.ts'),
      'utf8',
    );
    expect(src).toContain("from '../auth/middleware.js'");
    expect(src).toContain('makeActionTokenMiddleware');
    expect(src).toMatch(/router\.use\(['"]\/:id['"]\s*,\s*makeActionTokenMiddleware/);
  });

  it('agent.ts source installs the middleware on /:id/world', () => {
    const src = fs.readFileSync(
      path.resolve(__dirname, '../src/routes/agent.ts'),
      'utf8',
    );
    expect(src).toContain("from '../auth/middleware.js'");
    // `_requireActionToken` is the local middleware handle in agent.ts.
    expect(src).toMatch(/router\.get\(['"]\/:id\/world['"]\s*,\s*_requireActionToken/);
  });

  it('agent.ts source installs the middleware on /:id/messages', () => {
    const src = fs.readFileSync(
      path.resolve(__dirname, '../src/routes/agent.ts'),
      'utf8',
    );
    // `/messages` leaks message history; per contract §6 (post-2026-05-21
    // amendment) it must require auth like `/world`.
    expect(src).toMatch(/router\.get\(['"]\/:id\/messages['"]\s*,\s*_requireActionToken/);
  });
});

// ===========================================================================
// Contract §11.1 #17: public endpoints stay reachable without auth.
// ===========================================================================

describe('middleware: public endpoints unaffected (contract §11.1 #17)', () => {
  for (const route of PUBLIC_ROUTES) {
    it(`${route.method.toUpperCase()} ${route.path} → not 403 (no auth needed)`, async () => {
      const r = await (request(app) as any)[route.method](route.path);
      expect(r.status).not.toBe(403);
      expect(r.status).toBeLessThan(500);
    });
  }
});

// ===========================================================================
// extractBearerToken() unit tests — additional safety on the parser
// ===========================================================================

describe('extractBearerToken() (helper)', () => {
  it('returns null for empty / undefined / non-string inputs', () => {
    expect(extractBearerToken(undefined)).toBeNull();
    expect(extractBearerToken('')).toBeNull();
  });

  it('returns null when the scheme is not `Bearer ` (with trailing space)', () => {
    expect(extractBearerToken('Bearer')).toBeNull();
    expect(extractBearerToken('bearer agt_alex_x')).toBeNull();
    expect(extractBearerToken('Token agt_alex_x')).toBeNull();
  });

  it('returns null when the token does not start with agt_', () => {
    expect(extractBearerToken('Bearer wht_alex_x')).toBeNull();
    expect(extractBearerToken('Bearer randomgarbage')).toBeNull();
  });

  it('returns the token verbatim when properly prefixed', () => {
    expect(extractBearerToken('Bearer agt_alex_x')).toBe('agt_alex_x');
  });
});

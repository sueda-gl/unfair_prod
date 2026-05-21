// =============================================================================
// LAYER 3: Structural guard against re-introducing admin HTTP routes.
//
// The admin endpoints (`/api/admin/tick/status`, `/api/admin/reset`,
// `/api/admin/tick/trigger`) were converted to CLI scripts under
// `scripts/admin/`. They MUST NOT come back as HTTP endpoints, no matter how
// well-intentioned the "just for testing" patch is.
//
// This test reads `src/index.ts` as text and asserts that no admin route
// substring is present. It does not boot Express — purely textual, so
// regressions are caught early (a stray `app.get('/api/admin/...')` line
// fails CI before anyone has to think about it).
// =============================================================================

import { describe, it, expect } from 'vitest';
import fs from 'fs';
import path from 'path';
import { fileURLToPath } from 'url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

const INDEX_PATH = path.join(__dirname, '..', 'src', 'index.ts');

describe('Layer 3: admin HTTP routes are absent from src/index.ts', () => {
  const source = fs.readFileSync(INDEX_PATH, 'utf-8');

  it('contains no `/api/admin/` substring (any quoting style)', () => {
    // Catches `'/api/admin/...'`, `"/api/admin/..."`,
    // `` `/api/admin/...` ``, comments mentioning the route as code, etc.
    // The Layer-3 comment block in index.ts is allowed to reference admin
    // CLI commands but MUST NOT contain the HTTP path substring.
    expect(source).not.toContain('/api/admin/');
  });

  it('contains no `app.get(\'/api/admin` registration', () => {
    expect(source).not.toContain("app.get('/api/admin");
    expect(source).not.toContain('app.get("/api/admin');
  });

  it('contains no `app.post(\'/api/admin` registration', () => {
    expect(source).not.toContain("app.post('/api/admin");
    expect(source).not.toContain('app.post("/api/admin');
  });

  it('does not register an admin route via app.use either', () => {
    // Defensive: a future contributor might try to mount a sub-router at
    // /api/admin instead of registering individual handlers. Block that too.
    expect(source).not.toContain("app.use('/api/admin");
    expect(source).not.toContain('app.use("/api/admin');
  });
});

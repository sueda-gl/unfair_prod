#!/usr/bin/env tsx
// =============================================================================
// LAYER 3: Operator CLI for tick scheduler status.
// Replaces `GET /api/admin/tick/status`.
//
// Usage:
//   npm run admin:status
//
// Exit codes:
//   0 — success
//   2 — operational failure (e.g. DB cannot be opened)
//
// Output: JSON to stdout (mirrors the shape the HTTP endpoint returned).
//
// IMPORTANT — "running" semantics:
//   The HTTP endpoint reported the IN-PROCESS scheduler's running flag.
//   This CLI runs in a SEPARATE process from the live server, so its
//   `running` field reflects THIS process (always false — the CLI never
//   calls startScheduler). `next_tick_at` and `time_until_next_tick_ms`
//   are derived from `game_state.last_tick_at` in the shared DB and ARE
//   accurate cross-process.
// =============================================================================

import { getSchedulerStatus } from '../../src/tick/scheduler.js';
// Importing the db module ensures `initializeDatabase()` has run before any
// scheduler calls touch `game_state`. (Side-effect import; matches the
// pattern in src/index.ts:17.)
import '../../src/db/database.js';

try {
  const status = getSchedulerStatus();
  console.log(JSON.stringify(status, null, 2));
  process.exit(0);
} catch (err) {
  console.error(`admin:status failed: ${err instanceof Error ? err.message : err}`);
  process.exit(2);
}

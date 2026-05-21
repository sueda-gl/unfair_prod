#!/usr/bin/env tsx
// =============================================================================
// LAYER 3: Operator CLI to manually trigger a single game tick.
// Replaces `POST /api/admin/tick/trigger`.
//
// Usage:
//   npm run admin:trigger-tick
//
// Exit codes:
//   0 — success (tick processed)
//   2 — operational failure (scheduler/processor threw)
//
// Output: plain-text confirmation + the resulting next_tick_at to stdout.
//
// Concurrency note:
//   If the live server is running, its scheduler also fires `processTick()`
//   on its own cadence (default every 2 hours, checked once per minute).
//   `processTick()` runs inside a `db.transaction(...)` and SQLite WAL
//   serializes writers, so there's no corruption risk, but operators may
//   in principle observe back-to-back ticks if both processes fire near
//   the same minute. That's an operator-tooling tradeoff, not a safety
//   issue. Don't run this concurrently with the scheduler if you care
//   about tick spacing.
// =============================================================================

import { triggerTickManually, getSchedulerStatus } from '../../src/tick/scheduler.js';
import '../../src/db/database.js';

try {
  triggerTickManually();
  const status = getSchedulerStatus();
  console.log('tick processed manually');
  console.log(`next_tick_at: ${status.next_tick_at ?? 'now'}`);
  process.exit(0);
} catch (err) {
  console.error(`admin:trigger-tick failed: ${err instanceof Error ? err.message : err}`);
  process.exit(2);
}

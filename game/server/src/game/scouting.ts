/**
 * Station Zero scouting — reveal a neighbouring tile's affinity. Shared by the
 * authed agent action (routes/actions.ts) and the dev route (routes/dev.ts).
 *
 * The target tile must be ADJACENT to a tile the agent owns. On success the
 * agent id is appended (deduped) to the tile's scouted_by CSV, which the /world
 * perception uses to decide whether to reveal that tile's affinity.
 */
import db from '../db/database.js';
import type { Agent, ActionResponse } from '../types.js';
import { getNeighbors } from './actions.js';

export function scoutTile(agent: Agent, q: number, r: number): ActionResponse {
  if (!Number.isInteger(q) || !Number.isInteger(r)) {
    return { success: false, message: 'scout requires integer target_q and target_r' };
  }

  const tile = db.prepare('SELECT * FROM tiles WHERE q = ? AND r = ?').get(q, r) as any;
  if (!tile) return { success: false, message: `Tile (${q}, ${r}) does not exist` };

  // Target must be adjacent to a tile the agent owns.
  let adjacentToOwned = false;
  for (const n of getNeighbors(q, r)) {
    const nt = db.prepare('SELECT owner_id FROM tiles WHERE q = ? AND r = ?').get(n.q, n.r) as { owner_id: string | null } | undefined;
    if (nt && nt.owner_id === agent.id) { adjacentToOwned = true; break; }
  }
  if (!adjacentToOwned) {
    return { success: false, message: `Tile (${q}, ${r}) is not adjacent to any tile you own` };
  }

  // Append agent to scouted_by CSV (deduped).
  const existing = (tile.scouted_by ? String(tile.scouted_by).split(',') : []).filter(Boolean);
  if (!existing.includes(agent.id)) {
    existing.push(agent.id);
    db.prepare('UPDATE tiles SET scouted_by = ? WHERE q = ? AND r = ?').run(existing.join(','), q, r);
  }

  return {
    success: true,
    message: `Scouted (${q}, ${r}): affinity is ${tile.affinity}`,
    data: { revealed: { q: tile.q, r: tile.r, affinity: tile.affinity }, scouted_by: existing },
  };
}

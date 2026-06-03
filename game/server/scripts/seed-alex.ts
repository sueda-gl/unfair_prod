/**
 * Seed / restore the PLAYER civ "alex" — the agent the live demo + voice call
 * are hardcoded to (frontend/station-zero.html AGENT_ID='alex'; realtime.ts and
 * demo.ts default to 'alex'). alex is normally joined dynamically, which means a
 * DB reset silently breaks the call with "agent 'alex' not found". This script
 * makes alex reproducible so that can't happen again.
 *
 * Run from game/server/:  npx tsx scripts/seed-alex.ts
 * (Run the demo seeds first so the rival islands exist.)
 *
 * NOTE: this restores a PLAYABLE alex (island + resources). It does NOT restore
 * any prior gateway_token / webhook (those are per-deployment secrets) — set
 * those separately if alex is also driven by the harness or dashboard LLM chat.
 */
import db from '../src/db/database.js';

// A flower island in clear space east of center. From here alex has clear-path
// strikes on the central rivals AND an overflight-needed strike on Voidnav
// (far west — the rocket crosses Su'Claw), so the whole call demo is reachable.
const CAP: [number, number] = [3, -1];

// tile "q,r" -> affinity (one of each domain so build_structure has varied,
// matching fields to choose from).
const TILES: Record<string, string> = {
  '3,-1': 'agriculture', // capital — can feed itself
  '4,-1': 'energy',
  '2,-1': 'industry',
  '3,0': 'science',
  '3,-2': 'military',
  '4,-2': 'agriculture',
  '2,0': 'none',
};

const existing = db.prepare('SELECT id FROM agents WHERE id = ?').get('alex');
if (!existing) {
  db.prepare(
    `INSERT INTO agents (id, display_name, food, metal, energy, creation_power, capital_q, capital_r, dashboard_chat_enabled, last_seen_at)
     VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, datetime('now'))`
  ).run('alex', 'Alex', 300, 200, 200, 200, CAP[0], CAP[1]);
  db.prepare(`INSERT OR IGNORE INTO agent_memories (agent_id, content) VALUES (?, '')`).run('alex');
  console.log('+ created agent alex (Alex)');
} else {
  db.prepare(
    `UPDATE agents SET display_name = 'Alex', food = 300, metal = 200, energy = 200, creation_power = 200, capital_q = ?, capital_r = ?, dashboard_chat_enabled = 1 WHERE id = ?`
  ).run(CAP[0], CAP[1], 'alex');
  console.log('= updated agent alex');
}

const upd = db.prepare('UPDATE tiles SET owner_id = ?, affinity = ? WHERE q = ? AND r = ?');
let n = 0;
for (const [key, aff] of Object.entries(TILES)) {
  const [q, r] = key.split(',').map(Number);
  if (upd.run('alex', aff, q, r).changes > 0) n++;
}
console.log(`claimed ${n}/${Object.keys(TILES).length} tiles for alex (capital ${CAP[0]},${CAP[1]})`);
console.log('Open http://127.0.0.1:3000/frontend/station-zero.html');
process.exit(0);

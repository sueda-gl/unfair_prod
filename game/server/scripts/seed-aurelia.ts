/**
 * Seed the "Aurelia" colony — a new island on the live map decorated with the
 * PixelEngine whimsical-space structures (rendered by frontend/js/structures.js).
 *
 * Run from game/server/:  npx tsx scripts/seed-aurelia.ts
 * Idempotent; only touches the 'aurelia' agent + its 19 tiles.
 */
import db from '../src/db/database.js';

// Radius-2 hexagon centered at (-6,1) — a fully-unclaimed patch on the west side.
const TILES: Array<[number, number]> = [
  [-8, 1], [-8, 2], [-8, 3],
  [-7, 0], [-7, 1], [-7, 2], [-7, 3],
  [-6, -1], [-6, 0], [-6, 1], [-6, 2], [-6, 3],
  [-5, -1], [-5, 0], [-5, 1], [-5, 2],
  [-4, -1], [-4, 0], [-4, 1],
];
const CAP: [number, number] = [-6, 1];

const existing = db.prepare('SELECT id FROM agents WHERE id = ?').get('aurelia');
if (!existing) {
  db.prepare(
    `INSERT INTO agents (id, display_name, food, metal, energy, creation_power, capital_q, capital_r, last_seen_at)
     VALUES (?, ?, ?, ?, 120, 100, ?, ?, datetime('now'))`
  ).run('aurelia', 'Aurelia', 180, 100, CAP[0], CAP[1]);
  db.prepare(`INSERT OR IGNORE INTO agent_memories (agent_id, content) VALUES (?, '')`).run('aurelia');
  console.log('+ created agent aurelia');
} else {
  db.prepare(`UPDATE agents SET capital_q = ?, capital_r = ? WHERE id = ?`).run(CAP[0], CAP[1], 'aurelia');
  console.log('= updated agent aurelia');
}

const upd = db.prepare('UPDATE tiles SET owner_id = ?, affinity = ? WHERE q = ? AND r = ?');
let n = 0;
for (const [q, r] of TILES) {
  const info = upd.run('aurelia', 'industry', q, r);
  if (info.changes > 0) n++;
}
console.log(`claimed ${n}/${TILES.length} tiles for aurelia (capital ${CAP[0]},${CAP[1]})`);
console.log('Open http://127.0.0.1:3000/frontend/station-zero.html?fq=-6&fr=1&z=1.1');
process.exit(0);

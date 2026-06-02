/**
 * Seed "Everbloom" — a small neighbour island built solely from the 7 / 9 /
 * earthtilecorrect tiles (sprite override in frontend/js/map.js) with pools on
 * the green tiles (frontend/js/structures.js drawEverbloomPools).
 *
 * Run from game/server/:  npx tsx scripts/seed-everbloom.ts
 */
import db from '../src/db/database.js';

// Isolated cluster at the top edge, separate from the central island swarm.
const TILES: Array<[number, number]> = [
  [0, -7], [1, -7], [-1, -7], [0, -6], [0, -8], [1, -8], [-1, -6],
];
const CAP: [number, number] = [0, -7];

const existing = db.prepare('SELECT id FROM agents WHERE id = ?').get('everbloom');
if (!existing) {
  db.prepare(
    `INSERT INTO agents (id, display_name, food, metal, energy, creation_power, capital_q, capital_r, last_seen_at)
     VALUES (?, ?, ?, ?, 120, 100, ?, ?, datetime('now'))`
  ).run('everbloom', 'Everbloom', 160, 90, CAP[0], CAP[1]);
  db.prepare(`INSERT OR IGNORE INTO agent_memories (agent_id, content) VALUES (?, '')`).run('everbloom');
  console.log('+ created agent everbloom');
} else {
  db.prepare(`UPDATE agents SET capital_q = ?, capital_r = ? WHERE id = ?`).run(CAP[0], CAP[1], 'everbloom');
  console.log('= updated agent everbloom');
}

const upd = db.prepare('UPDATE tiles SET owner_id = ?, affinity = ? WHERE q = ? AND r = ?');
let n = 0;
for (const [q, r] of TILES) {
  if (upd.run('everbloom', 'agriculture', q, r).changes > 0) n++;
}
console.log(`claimed ${n}/${TILES.length} tiles for everbloom (capital ${CAP[0]},${CAP[1]})`);
process.exit(0);

/**
 * Seed a small local demo world: Su'Claw's island + two rival islands.
 *
 * Run from game/server/:  npx tsx scripts/seed-demo.ts
 * Idempotent for agents (won't duplicate); re-claims the same flowers.
 */

import db from '../src/db/database.js';

function ensureAgent(
  id: string,
  name: string,
  food: number,
  metal: number,
  capital: [number, number]
): void {
  const existing = db.prepare('SELECT id FROM agents WHERE id = ?').get(id);
  if (!existing) {
    db.prepare(
      `INSERT INTO agents (id, display_name, food, metal, energy, creation_power, capital_q, capital_r, last_seen_at)
       VALUES (?, ?, ?, ?, 120, 100, ?, ?, datetime('now'))`
    ).run(id, name, food, metal, capital[0], capital[1]);
    db.prepare(`INSERT OR IGNORE INTO agent_memories (agent_id, content) VALUES (?, '')`).run(id);
    console.log(`+ created agent ${id} (${name})`);
  } else {
    db.prepare(`UPDATE agents SET capital_q = ?, capital_r = ?, food = ?, metal = ?, energy = 120, creation_power = 100 WHERE id = ?`)
      .run(capital[0], capital[1], food, metal, id);
    console.log(`= updated agent ${id}`);
  }
}

// Hex flower: center + its 6 axial neighbors.
function flower(cq: number, cr: number): Array<[number, number]> {
  return [
    [cq, cr],
    [cq + 1, cr],
    [cq - 1, cr],
    [cq, cr + 1],
    [cq, cr - 1],
    [cq + 1, cr - 1],
    [cq - 1, cr + 1],
  ];
}

// Affinity is the tile type now. Tiles default to a rotating spread of domains
// (so each island reads as varied on the map), with optional per-tile overrides.
const DOMAIN_CYCLE = ['agriculture', 'energy', 'industry', 'science', 'military'];
function claim(agentId: string, coords: Array<[number, number]>, affinityMap: Record<string, string> = {}): void {
  const upd = db.prepare('UPDATE tiles SET owner_id = ?, affinity = ? WHERE q = ? AND r = ?');
  let n = 0;
  coords.forEach(([q, r], i) => {
    const aff = affinityMap[`${q},${r}`] || DOMAIN_CYCLE[i % DOMAIN_CYCLE.length];
    const info = upd.run(agentId, aff, q, r);
    if (info.changes > 0) n++;
  });
  console.log(`  claimed ${n} tiles for ${agentId}`);
}

// --- Su'Claw (the player) — center island, mostly farmland so a grazing
// creature has somewhere thematic to live. ---
ensureAgent('suclaw', "Su'Claw", 200, 120, [0, 0]);
claim('suclaw', flower(0, 0), {
  '0,0': 'agriculture',  // capital — can feed itself
  '1,0': 'agriculture',
  '-1,0': 'industry',
  '0,1': 'energy',       // power to sustain expansion past the free allowance
  '0,-1': 'science',
  '1,-1': 'military',
  '-1,1': 'none',
});

// --- Rivals, off to the sides, so the map reads like the Sparklings view. ---
ensureAgent('natlitch', 'Natlitch', 160, 80, [6, -3]);
claim('natlitch', flower(6, -3));

ensureAgent('voidnav', 'Voidnav', 140, 70, [-5, 4]);
claim('voidnav', flower(-5, 4));

ensureAgent('hexwitch', 'Hexwitch', 150, 75, [-3, -3]);
claim('hexwitch', flower(-3, -3));

ensureAgent('solpatch', 'Sol Patch', 170, 90, [4, 2]);
claim('solpatch', flower(4, 2));

console.log('\nSeed complete (5 civs). Open http://127.0.0.1:3000/frontend/station-zero.html');
process.exit(0);

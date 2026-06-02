/**
 * Pure hex geometry (axial coords) for line-of-flight / overflight checks.
 * No DB access — see overflight.ts for the stateful parts.
 */

// Hardcoded decorative colonies (scenery, not real rivals). Free to overfly,
// and never offered as attack targets.
export const DECORATIVE_CIVS = new Set(['aurelia', 'everbloom', 'eden']);

export function hexDistance(aq: number, ar: number, bq: number, br: number): number {
  return (Math.abs(aq - bq) + Math.abs(aq + ar - bq - br) + Math.abs(ar - br)) / 2;
}

interface Cube { x: number; y: number; z: number; }
function toCube(q: number, r: number): Cube { return { x: q, z: r, y: -q - r }; }

function cubeRound(x: number, y: number, z: number): { q: number; r: number } {
  let rx = Math.round(x), ry = Math.round(y), rz = Math.round(z);
  const dx = Math.abs(rx - x), dy = Math.abs(ry - y), dz = Math.abs(rz - z);
  if (dx > dy && dx > dz) rx = -ry - rz;
  else if (dy > dz) ry = -rx - rz;
  else rz = -rx - ry;
  return { q: rx, r: rz };
}

/** Hexes on the straight line from (aq,ar) to (bq,br), inclusive of both ends. */
export function hexLine(aq: number, ar: number, bq: number, br: number): Array<{ q: number; r: number }> {
  const n = hexDistance(aq, ar, bq, br);
  if (n === 0) return [{ q: aq, r: ar }];
  const a = toCube(aq, ar), b = toCube(bq, br);
  const out: Array<{ q: number; r: number }> = [];
  for (let i = 0; i <= n; i++) {
    const t = i / n;
    out.push(cubeRound(a.x + (b.x - a.x) * t, a.y + (b.y - a.y) * t, a.z + (b.z - a.z) * t));
  }
  return out;
}

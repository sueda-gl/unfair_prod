/**
 * Overflight clearances — Civ-style "open borders" for airspace.
 *
 * A strike's rocket flies from the attacker's nearest territory to the target.
 * If that flight path crosses a THIRD civ's territory, the attacker needs that
 * civ's overflight clearance first (logistics, not borders). Decorative
 * colonies are free to overfly.
 */

import db from '../db/database.js';
import { hexLine, hexDistance, DECORATIVE_CIVS } from './geo.js';

export function grantOverflight(grantorId: string, granteeId: string): void {
  db.prepare(`INSERT OR IGNORE INTO overflight_grants (grantor_id, grantee_id) VALUES (?, ?)`).run(grantorId, granteeId);
}

export function hasOverflight(grantorId: string, granteeId: string): boolean {
  const row = db.prepare(`SELECT 1 FROM overflight_grants WHERE grantor_id = ? AND grantee_id = ?`).get(grantorId, granteeId);
  return !!row;
}

/** The attacker's owned tile nearest the target — the strike's launch point. */
export function nearestOwnedTile(attackerId: string, tq: number, tr: number): { q: number; r: number } | null {
  const tiles = db.prepare(`SELECT q, r FROM tiles WHERE owner_id = ?`).all(attackerId) as { q: number; r: number }[];
  if (!tiles.length) return null;
  let best = tiles[0], bestD = Infinity;
  for (const t of tiles) {
    const d = hexDistance(t.q, t.r, tq, tr);
    if (d < bestD) { bestD = d; best = t; }
  }
  return best;
}

/**
 * Distinct THIRD-party real civs whose airspace the flight crosses. Uses a
 * CORRIDOR of width 1 — the straight flight line plus the tiles immediately
 * beside it — since a rocket passing close over a civ's island still overflies
 * their airspace. Excludes the launch & target tiles, the attacker, the
 * defender, unclaimed tiles, and decorative colonies.
 */
export function crossedCivs(
  launch: { q: number; r: number }, tq: number, tr: number, attackerId: string, defenderId: string
): string[] {
  const neighbors = (q: number, r: number) => [
    [q + 1, r], [q - 1, r], [q, r + 1], [q, r - 1], [q + 1, r - 1], [q - 1, r + 1],
  ];
  const cells = new Set<string>();
  for (const h of hexLine(launch.q, launch.r, tq, tr)) {
    cells.add(`${h.q},${h.r}`);
    for (const [nq, nr] of neighbors(h.q, h.r)) cells.add(`${nq},${nr}`);
  }
  const seen = new Set<string>();
  for (const key of cells) {
    const [q, r] = key.split(',').map(Number);
    if ((q === launch.q && r === launch.r) || (q === tq && r === tr)) continue;
    const row = db.prepare(`SELECT owner_id FROM tiles WHERE q = ? AND r = ?`).get(q, r) as { owner_id: string | null } | undefined;
    const o = row?.owner_id;
    if (!o || o === attackerId || o === defenderId || DECORATIVE_CIVS.has(o)) continue;
    seen.add(o);
  }
  return [...seen];
}

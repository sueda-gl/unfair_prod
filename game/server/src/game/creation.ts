/**
 * Station Zero creation — the shared "author a domain entity" pipeline used by
 * BOTH the authed agent action (routes/actions.ts) and the dev route
 * (routes/dev.ts), so the two can never diverge.
 *
 * Sprite generation is DEFERRED: the entity row is inserted immediately (and is
 * mechanically live from the next tick), the call returns right away, and the
 * sprite is generated in the background then patched in + broadcast. This is
 * because the agent's http_call defaults to a 10s timeout — a synchronous
 * RD/PixelEngine gen (~16s) would time the call out and risk a retry that
 * double-spends Creation Power.
 */
import db from '../db/database.js';
import type { Agent, ActionResponse } from '../types.js';
import { GAME_CONSTANTS } from '../types.js';
import { validateAndDerive, composePrompt, composeSubject, DOMAIN_REF } from './domains.js';
import { generateAsset } from '../assets/generate.js';
import { broadcastEntityCreated, broadcastGameEvent } from './broadcast.js';

export interface CreateEntityOpts {
  domain: string;
  name?: string;
  subject?: string;
  profile: Record<string, number>;
  target_q?: number;
  target_r?: number;
}

// Persist a public event AND broadcast it (create events used to be WS-only).
function logEvent(actorId: string | null, type: string, description: string, data?: object) {
  db.prepare(`INSERT INTO events (type, actor_id, description, data) VALUES (?, ?, ?, ?)`)
    .run(type, actorId, description, data ? JSON.stringify(data) : null);
  broadcastGameEvent({ type, description, actor_id: actorId, data });
}

// Background: generate the sprite AFTER the entity exists, patch the row, then
// broadcast entity_created so the canvas renders it with a valid sprite.
async function generateSpriteInBackground(entityId: number, domainKey: string, subject: string): Promise<void> {
  try {
    const sprite = await generateAsset(
      'building', composeSubject(domainKey, subject), DOMAIN_REF[domainKey] || 'forge', composePrompt(domainKey, subject)
    );
    db.prepare('UPDATE entities SET sprite_url = ? WHERE id = ?').run(sprite.sprite_url, entityId);
    const row = db.prepare(
      `SELECT e.*, a.display_name as owner_name FROM entities e LEFT JOIN agents a ON e.owner_id = a.id WHERE e.id = ?`
    ).get(entityId) as any;
    if (row) {
      broadcastEntityCreated({
        id: row.id, owner_id: row.owner_id, owner_name: row.owner_name, q: row.q, r: row.r,
        name: row.name, kind: row.kind, sprite_url: row.sprite_url,
        produces_food: row.produces_food, produces_metal: row.produces_metal,
      });
    }
  } catch (e) {
    console.error(`[creation] sprite generation failed for entity #${entityId}:`, e);
  }
}

/**
 * Validate a domain + Creation-Power profile, derive the entity's effects (with
 * the tile affinity ×1.5 bonus baked in), insert it, and kick off async sprite
 * gen. Returns immediately. Failures (bad domain, over-budget CP, unowned tile)
 * come back as { success:false, message }.
 */
export async function createDomainEntity(agent: Agent, opts: CreateEntityOpts): Promise<ActionResponse> {
  const domainKey = String(opts.domain || '');
  const profile = (opts.profile || {}) as Record<string, number>;

  // Resolve target tile: explicit q/r, else capital, else first owned.
  let tq = opts.target_q, tr = opts.target_r;
  if (tq === undefined || tr === undefined) {
    if (agent.capital_q !== null && agent.capital_r !== null) { tq = agent.capital_q; tr = agent.capital_r; }
    else {
      const t = db.prepare('SELECT q, r FROM tiles WHERE owner_id = ? LIMIT 1').get(agent.id) as { q: number; r: number } | undefined;
      if (!t) return { success: false, message: 'You own no tiles to place an entity on' };
      tq = t.q; tr = t.r;
    }
  }
  const tile = db.prepare('SELECT * FROM tiles WHERE q = ? AND r = ?').get(tq, tr) as any;
  if (!tile || tile.owner_id !== agent.id) {
    return { success: false, message: `Tile (${tq}, ${tr}) is not owned by you` };
  }

  // The one rule: valid domain + axes + Σ(allocation) ≤ available Creation Power.
  const v = validateAndDerive(domainKey, profile, agent.creation_power ?? 0);
  if (!v.ok) return { success: false, message: v.error, data: { creation_power: agent.creation_power ?? 0 } };
  const eff = v.effects;

  // Tile AFFINITY bonus: ×1.5 the output resource when the tile matches the domain.
  const affinityMatch = tile.affinity === domainKey;
  if (affinityMatch) {
    if (eff.produces_food) eff.produces_food = Math.round(eff.produces_food * GAME_CONSTANTS.AFFINITY_BONUS);
    if (eff.produces_energy) eff.produces_energy = Math.round(eff.produces_energy * GAME_CONSTANTS.AFFINITY_BONUS);
    if (eff.produces_materials) eff.produces_materials = Math.round(eff.produces_materials * GAME_CONSTANTS.AFFINITY_BONUS);
    if (eff.produces_research) eff.produces_research = Math.round(eff.produces_research * GAME_CONSTANTS.AFFINITY_BONUS);
    if (eff.produces_force) eff.produces_force = Math.round(eff.produces_force * GAME_CONSTANTS.AFFINITY_BONUS);
  }

  const entityName = opts.name || v.domain.label;
  const subject = String(opts.subject || opts.name || v.domain.label);

  // Insert immediately with a placeholder sprite; deduct CP. Sprite arrives async.
  const id = db.transaction(() => {
    db.prepare('UPDATE agents SET creation_power = creation_power - ? WHERE id = ?').run(eff.committedCP, agent.id);
    const info = db.prepare(
      `INSERT INTO entities (owner_id, q, r, name, kind, sprite_url, domain, profile,
         produces_food, produces_metal, produces_energy, produces_research, produces_force, upkeep_food, upkeep_energy, resilience)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`
    ).run(
      agent.id, tq, tr, entityName, domainKey, '', domainKey, JSON.stringify(v.normalized),
      eff.produces_food, eff.produces_materials, eff.produces_energy, eff.produces_research, eff.produces_force,
      eff.upkeep_food, eff.upkeep_energy, eff.resilience
    );
    return Number(info.lastInsertRowid);
  })();

  logEvent(agent.id, 'create', `${agent.display_name} created ${entityName} (${v.domain.label}) at (${tq}, ${tr})`,
    { tile: { q: tq, r: tr }, name: entityName, domain: domainKey, cp: eff.committedCP });

  void generateSpriteInBackground(id, domainKey, subject);

  return {
    success: true,
    message: `Created ${entityName} (${v.domain.label}) at (${tq}, ${tr})${affinityMatch ? ' — tile affinity ×1.5' : ''}. Spent ${eff.committedCP} CP; sprite is rendering.`,
    data: {
      entity: {
        id, owner_id: agent.id, q: tq, r: tr, name: entityName, domain: domainKey, profile: v.normalized,
        produces_food: eff.produces_food, produces_metal: eff.produces_materials, produces_energy: eff.produces_energy,
        produces_research: eff.produces_research, produces_force: eff.produces_force,
        upkeep_food: eff.upkeep_food, upkeep_energy: eff.upkeep_energy, resilience: eff.resilience,
      },
      derived: eff,
      affinity_match: affinityMatch,
      tile_affinity: tile.affinity,
    },
  };
}

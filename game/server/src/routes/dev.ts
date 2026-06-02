/**
 * Dev-only routes — NOT mounted behind action-token auth.
 *
 * Local/demo exercising of the creation pipeline. Do NOT expose on a public
 * deployment (no auth, triggers paid sprite generation). The authed,
 * agent-facing versions of create + scout live in routes/actions.ts and call
 * the SAME shared modules (game/creation.ts, game/scouting.ts), so the dev and
 * agent paths can't diverge. The legacy "cow" form below is dev-only.
 */

import { Router, Request, Response } from 'express';
import db from '../db/database.js';
import { generateAsset } from '../assets/generate.js';
import { broadcastEntityCreated, broadcastGameEvent } from '../game/broadcast.js';
import { createDomainEntity } from '../game/creation.js';
import { scoutTile } from '../game/scouting.js';

const router = Router();

/**
 * POST /api/dev/create-entity
 *
 * Domain form (the real model) → delegates to the shared createDomainEntity:
 *   { agent_id, domain, name?, subject?, profile: {axisKey: cp}, q?, r? }
 * Legacy form (back-compat with the cow demo, dev-only):
 *   { agent_id, prompt, name, produces_food?, produces_metal?, kind?, q?, r? }
 */
router.post('/create-entity', async (req: Request, res: Response) => {
  const b = (req.body || {}) as Record<string, any>;
  const { agent_id, name } = b;

  if (!agent_id) return res.status(400).json({ error: 'agent_id is required' });
  const agent = db.prepare('SELECT * FROM agents WHERE id = ?').get(agent_id) as any;
  if (!agent) return res.status(404).json({ error: `agent '${agent_id}' not found` });

  // ---- DOMAIN form → shared pipeline (deferred sprite) ----
  if (b.domain) {
    const result = await createDomainEntity(agent, {
      domain: b.domain,
      name,
      subject: b.subject || b.prompt,
      profile: (b.profile || {}) as Record<string, number>,
      target_q: b.q,
      target_r: b.r,
    });
    return res.status(result.success ? 200 : 400).json(result);
  }

  // ---- LEGACY form (back-compat cow): prompt + produces_food (dev-only, sync) ----
  // Resolve target tile: explicit q/r, else capital, else first owned.
  let tq = b.q, tr = b.r;
  if (tq === undefined || tr === undefined) {
    if (agent.capital_q !== null && agent.capital_r !== null) { tq = agent.capital_q; tr = agent.capital_r; }
    else {
      const t = db.prepare('SELECT q, r FROM tiles WHERE owner_id = ? LIMIT 1').get(agent_id) as any;
      if (!t) return res.status(400).json({ error: 'agent owns no tiles to place an entity on' });
      tq = t.q; tr = t.r;
    }
  }
  const tile = db.prepare('SELECT * FROM tiles WHERE q = ? AND r = ?').get(tq, tr) as any;
  if (!tile || tile.owner_id !== agent_id) {
    return res.status(400).json({ error: `tile (${tq},${tr}) is not owned by ${agent_id}` });
  }

  if (!b.prompt) return res.status(400).json({ error: 'provide either {domain, profile, subject} or legacy {prompt}' });
  let sprite;
  try {
    // legacy/non-domain entities are creatures -> creature category (RD fallback inside)
    sprite = await generateAsset('creature', String(b.prompt), 'fox', String(b.prompt));
  } catch (e) { return res.status(502).json({ error: 'sprite generation failed', details: String(e) }); }

  const info = db.prepare(
    `INSERT INTO entities (owner_id, q, r, name, kind, sprite_url, produces_food, produces_metal)
     VALUES (?, ?, ?, ?, ?, ?, ?, ?)`
  ).run(agent_id, tq, tr, name || 'Creature', b.kind || 'creature', sprite.sprite_url, Number(b.produces_food) || 0, Number(b.produces_metal) || 0);
  const entity = {
    id: Number(info.lastInsertRowid), owner_id: agent_id, owner_name: agent.display_name, q: tq, r: tr,
    name: name || 'Creature', kind: b.kind || 'creature', sprite_url: sprite.sprite_url,
    produces_food: Number(b.produces_food) || 0, produces_metal: Number(b.produces_metal) || 0,
  };
  broadcastEntityCreated(entity);
  broadcastGameEvent({ type: 'create', actor_id: agent_id, description: `${agent.display_name} created ${entity.name} at (${tq}, ${tr})`, data: { tile: { q: tq, r: tr }, name: entity.name } });
  return res.json({ success: true, entity, rd: { balance_cost: sprite.balanceCost, remaining_balance: sprite.remainingBalance } });
});

/**
 * POST /api/dev/scout — reveal a neighboring tile's affinity (delegates to the
 * shared scoutTile). body: { agent_id, q, r }
 */
router.post('/scout', (req: Request, res: Response) => {
  const b = (req.body || {}) as Record<string, any>;
  const { agent_id } = b;
  if (!agent_id) return res.status(400).json({ error: 'agent_id is required' });
  const agent = db.prepare('SELECT * FROM agents WHERE id = ?').get(agent_id) as any;
  if (!agent) return res.status(404).json({ error: `agent '${agent_id}' not found` });

  const result = scoutTile(agent, Number(b.q), Number(b.r));
  return res.status(result.success ? 200 : 400).json(result);
});

// DELETE /api/dev/entities — clear all entities (demo reset).
router.delete('/entities', (_req: Request, res: Response) => {
  const info = db.prepare('DELETE FROM entities').run();
  res.json({ success: true, deleted: info.changes });
});

export default router;

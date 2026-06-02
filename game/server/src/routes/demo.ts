/**
 * Demo-orchestration routes — the bridge from the agent's voice-call tool calls
 * to REAL game side effects. NOT behind action-token auth (local/demo only).
 *
 * The browser's tool handler (frontend/js/demo-actions.js) calls these when the
 * agent emits a function call on the live call:
 *   - POST /api/demo/attack  → real declareAttack() (metal committed, pending attack queued)
 *   - POST /api/demo/tick    → real processTick() (resolves the pending attack now;
 *                               Phase 3 calls this at the rocket's impact frame)
 * Builds reuse the existing /api/dev/create-entity (the real creation pipeline).
 */

import { Router, Request, Response } from 'express';
import db from '../db/database.js';
import { declareAttack } from '../game/actions.js';
import { processTick } from '../tick/processor.js';
import { grantOverflight } from '../game/overflight.js';
import type { Agent } from '../types.js';

const router = Router();

function getAgent(id: string): Agent | undefined {
  return db.prepare('SELECT * FROM agents WHERE id = ?').get(id) as Agent | undefined;
}

// Resolve an agent by id OR display name (the agent speaks names on the call).
function resolveAgentId(v: string): string | null {
  const row = db.prepare('SELECT id FROM agents WHERE id = ? OR display_name = ? LIMIT 1').get(v, v) as { id: string } | undefined;
  return row?.id || null;
}

// POST /api/demo/attack { agent_id, target_q, target_r, commitment }
router.post('/attack', (req: Request, res: Response) => {
  const b = (req.body || {}) as Record<string, any>;
  const agentId = String(b.agent_id || '');
  const tq = Number(b.target_q);
  const tr = Number(b.target_r);
  const commitment = Number(b.commitment);

  const agent = getAgent(agentId);
  if (!agent) return res.status(404).json({ error: `agent '${agentId}' not found` });
  if (!Number.isInteger(tq) || !Number.isInteger(tr)) {
    return res.status(400).json({ error: 'target_q and target_r (integers) are required' });
  }
  if (!(commitment > 0)) return res.status(400).json({ error: 'commitment (positive number) is required' });

  const result = declareAttack(agent, tq, tr, commitment);
  return res.status(result.success ? 200 : 400).json(result);
});

// POST /api/demo/tick — resolve a tick now (resolves pending attacks, runs economy).
router.post('/tick', (_req: Request, res: Response) => {
  const result = processTick();
  return res.json({ success: true, result });
});

// POST /api/demo/overflight { grantor, grantee } (id or display name)
// grantor lets grantee fly strikes over grantor's territory.
router.post('/overflight', (req: Request, res: Response) => {
  const b = (req.body || {}) as Record<string, any>;
  const grantor = resolveAgentId(String(b.grantor_id ?? b.grantor ?? ''));
  const grantee = resolveAgentId(String(b.grantee_id ?? b.grantee ?? ''));
  if (!grantor || !grantee) {
    return res.status(400).json({ error: 'grantor and grantee (agent id or display name) are required' });
  }
  grantOverflight(grantor, grantee);
  return res.json({ success: true, grantor, grantee });
});

export default router;

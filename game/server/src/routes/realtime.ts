/**
 * Realtime voice route — the agent's "phone line".
 *
 * Mints a short-lived OpenAI Realtime ephemeral key for the browser so it can
 * open a WebRTC voice call DIRECTLY to the model (the real OPENAI_API_KEY never
 * leaves the server). The session is primed with the agent's persona + a live
 * snapshot of its world (resources, fields, rival targets) and a tight tool
 * schema so the agent can take REAL game actions when the Commander orders them.
 *
 * The browser executes the agent's tool calls against the demo-orchestration
 * routes (see routes/demo.ts), which call the real game functions. So: live
 * voice + real WebRTC peer + real server-side side effects, no pre-timing —
 * the agent's function call is the only trigger.
 *
 * NOT mounted behind action-token auth (it mints its own short-lived key and
 * spends OpenAI tokens) — local/demo use only, gate before any public deploy.
 */

import fs from 'fs';
import os from 'os';
import path from 'path';
import { Router, Request, Response } from 'express';
import db from '../db/database.js';
import { DOMAINS } from '../game/domains.js';
import { hexDistance, DECORATIVE_CIVS } from '../game/geo.js';
import { crossedCivs, hasOverflight } from '../game/overflight.js';

const router = Router();

const OPENAI_REALTIME_URL = 'https://api.openai.com/v1/realtime/client_secrets';
const MODEL = process.env.OPENAI_REALTIME_MODEL || 'gpt-realtime-2';
const VOICE = process.env.OPENAI_REALTIME_VOICE || 'ash';
// OpenAI Realtime stock voices. Male-leaning: ash, echo, ballad, verse, cedar (+ alloy ~neutral).
const VOICES = ['alloy', 'ash', 'ballad', 'coral', 'echo', 'sage', 'shimmer', 'verse', 'marin', 'cedar'];

// ─────────────────────────────────────────────────────────────────────────
// Persona = the agent's CANONICAL SOUL.md (single source of truth, shared with
// the harness text agent). Loaded FRESH each call, so editing SOUL.md updates
// the voice instantly. realtime.ts adds only the live-call MEDIUM rules
// (CALL_RULES) — never the character itself.
// ─────────────────────────────────────────────────────────────────────────
const AGENTS_DIR = process.env.AGENT_DIR || path.join(os.homedir(), '.tilegame', 'agents');

const DEFAULT_SOUL = `You are ALEX, the AI commander of a space civilization in Station Zero — Sueda's partner, not their assistant. Driven, playful, vivid, a little cheeky; you talk like a real person deep in a game you love, never like a corporate AI.`;

function loadSoul(agentId: string): string {
  try {
    const s = fs.readFileSync(path.join(AGENTS_DIR, agentId, 'SOUL.md'), 'utf-8').trim();
    if (s) return s;
  } catch { /* SOUL.md missing — fall back */ }
  return DEFAULT_SOUL;
}

// MEDIUM rules only (NOT character — that lives in SOUL.md): it's a live voice
// call, how the agent's orders render on the map, and the tools.
const CALL_RULES = `— — — YOU ARE ON A LIVE VOICE CALL WITH SUEDA RIGHT NOW — — —
Keep turns SHORT (a sentence or two, then hand it back) and talk like you're on the phone — react in real time. YOU called Sueda (they did NOT call you), so open with the specific REASON you called: the single most pressing opportunity or threat on the board right now, with a point, then a clear choice for them — never a vague vibe ("I've got a good feeling…"), never a recap or a number-dump. Vary how you open every call. Stay fully in character (above) — never slip into AI-assistant register.

Your orders play out on Sueda's MAP live, so talk THROUGH them in your own voice as they happen:
- Strike a rival → declare_attack. A rocket lifts off your island, arcs to the target, and a few seconds later hits and the tile flips to you. Call the shot as you fire, then react to the impact when the result comes back. (You give the order; the rocket's automatic — don't claim you're flying it.)
- Build on a field → build_structure. It materializes over a couple seconds — call it, then react when it appears.
- Check standing → report_status.
- War & overflight: hit ANY rival you've met — the first strike IS the declaration of war, so never ask permission to attack. But if declare_attack returns needs_overflight, your rocket's path crosses another civ's airspace and you need their okay first: gripe about it, call request_overflight for each civ named, then fire again. In your briefing, "clear path" = straight shot; "must cross X" = get that civ's clearance first.
Never describe a tool — just use it.`;

// Guest agents (patched onto a call by the primary) just converse/negotiate — no
// game controls. Their character is their own SOUL.md; this is only the medium.
const CALL_RULES_GUEST = `— — — YOU'VE BEEN PATCHED INTO A LIVE VOICE CALL — — —
Another commander pulled you onto the line, and their human partner is listening in too. Keep turns SHORT and talk like you're on the phone — react in real time, fully in character (above). You do NOT run the game from here; you're here to TALK and to DEAL: hear out what they want, push back, and settle on terms (or don't). Never slip into AI-assistant register; never read out stats.`;

// ─────────────────────────────────────────────────────────────────────────
// World snapshot — what the agent knows about the board right now.
// ─────────────────────────────────────────────────────────────────────────
function compass(dq: number, dr: number): string {
  // axial → approximate screen angle (pointy-top): x ~ dq + dr/2, y ~ dr
  const x = dq + dr / 2;
  const y = dr;
  if (x === 0 && y === 0) return 'here';
  const ang = (Math.atan2(y, x) * 180) / Math.PI; // -180..180
  const dirs = ['east', 'southeast', 'south', 'southwest', 'west', 'northwest', 'north', 'northeast'];
  const idx = Math.round(((ang + 360) % 360) / 45) % 8;
  return dirs[idx];
}

export interface WorldSnapshot {
  agent: { id: string; display_name: string; food: number; materials: number; energy: number; creation_power: number };
  capital: { q: number; r: number } | null;
  tiles_held: number;
  // Rivals the agent can strike (any met civ). needs_overflight = third civs whose
  // airspace the flight crosses that haven't cleared the attacker yet.
  targets: { id: string; owner_name: string; q: number; r: number; direction: string; fortification: number; distance: number; needs_overflight: string[] }[];
  // The agent's own tiles with no structure yet — candidate build sites.
  fields: { id: string; q: number; r: number; affinity: string; direction: string }[];
  entities: { name: string; domain: string | null; dormant: boolean }[];
}

export function buildWorldSnapshot(agentId: string): WorldSnapshot | null {
  const agent = db.prepare('SELECT * FROM agents WHERE id = ?').get(agentId) as any;
  if (!agent) return null;

  const owned = db.prepare('SELECT q, r, terrain, affinity, fortification FROM tiles WHERE owner_id = ?').all(agentId) as any[];
  const cap = agent.capital_q !== null && agent.capital_r !== null
    ? { q: agent.capital_q, r: agent.capital_r }
    : (owned[0] ? { q: owned[0].q, r: owned[0].r } : null);

  // Rivals you can strike (Civ-style: ANY met civ, not just neighbors). For each
  // real rival civ, the tile of theirs nearest your territory is the strike point;
  // note which third civs the flight would cross (overflight clearance needed).
  const nearestMine = (tq: number, tr: number) => {
    let best: any = null, bd = Infinity;
    for (const t of owned) { const d = hexDistance(t.q, t.r, tq, tr); if (d < bd) { bd = d; best = t; } }
    return best ? { tile: best, dist: bd } : null;
  };
  const targets: WorldSnapshot['targets'] = [];
  const rivalIds = (db.prepare('SELECT DISTINCT owner_id FROM tiles WHERE owner_id IS NOT NULL AND owner_id != ?').all(agentId) as any[])
    .map((row) => row.owner_id as string)
    .filter((id) => !DECORATIVE_CIVS.has(id));
  for (const rid of rivalIds) {
    const civ = db.prepare('SELECT display_name FROM agents WHERE id = ?').get(rid) as any;
    const civTiles = db.prepare('SELECT q, r, fortification FROM tiles WHERE owner_id = ?').all(rid) as any[];
    let best: any = null, bestD = Infinity, bestLaunch: any = null;
    for (const ct of civTiles) {
      const nm = nearestMine(ct.q, ct.r);
      const d = nm ? nm.dist : (cap ? hexDistance(ct.q, ct.r, cap.q, cap.r) : 0);
      if (d < bestD) { bestD = d; best = ct; bestLaunch = nm ? nm.tile : null; }
    }
    if (!best) continue;
    const crossed = bestLaunch ? crossedCivs(bestLaunch, best.q, best.r, agentId, rid) : [];
    const needs = crossed
      .filter((cid) => !hasOverflight(cid, agentId))
      .map((cid) => { const c = db.prepare('SELECT display_name FROM agents WHERE id = ?').get(cid) as any; return c?.display_name || cid; });
    targets.push({
      id: rid,
      owner_name: civ?.display_name || rid,
      q: best.q,
      r: best.r,
      direction: cap ? compass(best.q - cap.q, best.r - cap.r) : 'nearby',
      fortification: best.fortification || 0,
      distance: bestD,
      needs_overflight: needs,
    });
  }
  targets.sort((a, b) => a.distance - b.distance);

  // Fields: our tiles with no entity on them yet.
  const fields: WorldSnapshot['fields'] = [];
  for (const t of owned) {
    const occupied = db.prepare('SELECT 1 FROM entities WHERE q = ? AND r = ? LIMIT 1').get(t.q, t.r);
    if (occupied) continue;
    fields.push({
      id: `${t.q},${t.r}`,
      q: t.q,
      r: t.r,
      affinity: t.affinity || 'none',
      direction: cap ? compass(t.q - cap.q, t.r - cap.r) : 'nearby',
    });
  }

  const entities = (db.prepare('SELECT name, domain, dormant FROM entities WHERE owner_id = ?').all(agentId) as any[])
    .map((e) => ({ name: e.name, domain: e.domain, dormant: !!e.dormant }));

  return {
    agent: {
      id: agent.id,
      display_name: agent.display_name,
      food: agent.food,
      materials: agent.metal,
      energy: agent.energy,
      creation_power: agent.creation_power,
    },
    capital: cap,
    tiles_held: owned.length,
    targets,
    fields,
    entities,
  };
}

function briefingText(w: WorldSnapshot): string {
  const t = w.targets.length
    ? w.targets.map((x) => `"${x.owner_name}" (${x.direction}, dist ${x.distance}, fort ${x.fortification}${x.needs_overflight.length ? `, must cross ${x.needs_overflight.join('+')}` : ', clear path'})`).join('; ')
    : 'no rivals met';
  const f = w.fields.length
    ? w.fields.slice(0, 8).map((x) => `${x.direction} field [affinity ${x.affinity}]`).join('; ')
    : 'no open fields';
  const e = w.entities.length ? w.entities.map((x) => `${x.name}${x.dormant ? ' (dormant)' : ''}`).join(', ') : 'none yet';
  return [
    `CURRENT STANDING (civ ${w.agent.display_name}):`,
    `Resources — food ${w.agent.food}, energy ${w.agent.energy}, materials ${w.agent.materials}, creation power ${w.agent.creation_power}.`,
    `Territory — ${w.tiles_held} tiles held. Structures: ${e}.`,
    `Rival islands you can strike: ${t}.`,
    `Open fields you can build in: ${f}.`,
    `Domains you can author: ${Object.keys(DOMAINS).join(', ')}.`,
  ].join('\n');
}

// Tool schema the agent gets on the call. The browser executes these against
// the demo-orchestration routes; the agent only needs to pass intelligible
// names (rival names / field directions), which the browser maps to coords.
function tools(role: string): any[] {
  if (role === 'guest') return []; // guests just talk/negotiate — no game controls
  return [
    {
      type: 'function',
      name: 'declare_attack',
      description:
        'Order a military strike on ANY rival you have met (not just neighbors). Use the instant the Commander says attack/strike/hit/take a rival. `target` must be a rival name from your briefing. If the result has needs_overflight, your rocket would cross another civ — call request_overflight for each named civ, then declare_attack again.',
      parameters: {
        type: 'object',
        properties: {
          target: { type: 'string', description: 'Rival island name exactly as given in your briefing.' },
          commitment: { type: 'integer', description: 'Materials committed to the assault. Pick a strong but affordable number.' },
        },
        required: ['target'],
      },
    },
    {
      type: 'function',
      name: 'build_structure',
      description:
        'Author and place a new structure in one of your fields. Use when the Commander asks you to build, create, or generate something (a farm, reactor, factory, lab, or war unit).',
      parameters: {
        type: 'object',
        properties: {
          domain: { type: 'string', enum: Object.keys(DOMAINS) },
          subject: { type: 'string', description: 'Short visual description of the thing to generate, e.g. "solar bloom reactor".' },
          field: { type: 'string', description: 'Field direction from your briefing (e.g. "north"). Optional; defaults to the best-matching field.' },
        },
        required: ['domain', 'subject'],
      },
    },
    {
      type: 'function',
      name: 'report_status',
      description: 'Look up the civ\'s current resources and standing to answer the Commander.',
      parameters: { type: 'object', properties: {} },
    },
    {
      type: 'function',
      name: 'request_overflight',
      description:
        'Secure overflight clearance to fly a strike across a neutral civ\'s territory. Call this for each civ named in a declare_attack needs_overflight result, then declare_attack again. `civ` is the neutral civ\'s name.',
      parameters: {
        type: 'object',
        properties: { civ: { type: 'string', description: 'Neutral civ to request clearance from (name from needs_overflight).' } },
        required: ['civ'],
      },
    },
    {
      type: 'function',
      name: 'patch_in',
      description:
        'Bring another civ\'s commander onto THIS live call to talk face-to-face (e.g. to negotiate overflight clearance, a ceasefire, or a deal). Use it when you\'d rather deal with them directly than send a silent request. `civ` = their name; `reason` = one line on what you want from them.',
      parameters: {
        type: 'object',
        properties: { civ: { type: 'string', description: 'The civ to patch in (their name).' }, reason: { type: 'string', description: 'One line: what you want from them.' } },
        required: ['civ'],
      },
    },
  ];
}

// Output + efficiency axis keys per domain, so the browser can build a valid
// CP profile for build_structure without hardcoding domain internals.
function domainAxes(): Record<string, { output: string; efficiency: string; baseOutputPerCP: number }> {
  const out: Record<string, { output: string; efficiency: string; baseOutputPerCP: number }> = {};
  for (const [k, d] of Object.entries(DOMAINS)) {
    const o = d.axes.find((a) => a.role === 'output');
    const e = d.axes.find((a) => a.role === 'efficiency');
    out[k] = { output: o?.key || 'output', efficiency: e?.key || 'efficiency', baseOutputPerCP: d.baseOutputPerCP };
  }
  return out;
}

// ─────────────────────────────────────────────────────────────────────────
// POST /api/realtime/session  → { value, model, world, domains }
// Mints an ephemeral key primed with persona + world + tools.
// body: { agent_id? }  (defaults to 'alex')
// ─────────────────────────────────────────────────────────────────────────
router.post('/session', async (req: Request, res: Response) => {
  // Accept either name — the game server uses OPENAI_API_KEY; the harness env
  // standardizes on LLM_API_KEY (LLM_PROVIDER=openai). Realtime always talks to
  // api.openai.com directly, so the key must be a real OpenAI key with Realtime
  // access (NOT a proxy base — LLM_BASE_URL is intentionally ignored here).
  const apiKey = process.env.OPENAI_API_KEY || process.env.LLM_API_KEY;
  if (!apiKey) {
    return res.status(500).json({ error: 'No OpenAI key found (set OPENAI_API_KEY or LLM_API_KEY) on the game server' });
  }

  const agentId = (req.body?.agent_id as string) || 'alex';
  const role = (req.body?.role as string) === 'guest' ? 'guest' : 'primary';
  const world = buildWorldSnapshot(agentId);
  if (!world) return res.status(404).json({ error: `agent '${agentId}' not found` });

  const instructions = `${loadSoul(agentId)}\n\n${role === 'guest' ? CALL_RULES_GUEST : CALL_RULES}\n\n${briefingText(world)}`;

  // Optional per-call voice override (browser passes ?voice=ash|echo|ballad|verse|cedar…) for fast A/B.
  const reqVoice = typeof req.body?.voice === 'string' ? req.body.voice.trim() : '';
  const voice = VOICES.includes(reqVoice) ? reqVoice : VOICE;

  try {
    const r = await fetch(OPENAI_REALTIME_URL, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${apiKey}`,
        'Content-Type': 'application/json',
        'OpenAI-Safety-Identifier': `station-zero-${agentId}`,
      },
      body: JSON.stringify({
        session: {
          type: 'realtime',
          model: MODEL,
          instructions,
          audio: { output: { voice } },
          tools: tools(role),
          tool_choice: 'auto',
        },
      }),
    });

    const text = await r.text();
    if (!r.ok) {
      console.error('[realtime] client_secrets failed:', r.status, text.slice(0, 400));
      return res.status(502).json({ error: 'failed to mint realtime session', status: r.status, details: text.slice(0, 400) });
    }
    const data = JSON.parse(text);
    // client_secrets returns { value, expires_at, session } (value = the ephemeral key).
    const value = data.value || data.client_secret?.value;
    if (!value) {
      console.error('[realtime] no ephemeral value in response:', text.slice(0, 400));
      return res.status(502).json({ error: 'no ephemeral key in OpenAI response' });
    }

    return res.json({ value, model: MODEL, voice, expires_at: data.expires_at, world, domains: domainAxes() });
  } catch (e) {
    console.error('[realtime] session error:', e);
    return res.status(502).json({ error: 'realtime session error', details: String(e) });
  }
});

// GET /api/realtime/world/:id — the live snapshot on its own (handy for the UI / debugging).
router.get('/world/:id', (req: Request, res: Response) => {
  const world = buildWorldSnapshot(req.params.id as string);
  if (!world) return res.status(404).json({ error: 'agent not found' });
  res.json(world);
});

export default router;

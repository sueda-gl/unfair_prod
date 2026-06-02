/**
 * demo-actions.js — executes the agent's voice-call tool calls as REAL game actions.
 *
 * Registers window.StationCall.onToolCall (set up by voicecall.js). When alex calls
 * a tool on the live call, this maps the agent's spoken target/field → real coords
 * from the world snapshot, hits the real game endpoints, and returns a tight result
 * for the agent to speak. It also dispatches 'station:attack' / 'station:build'
 * CustomEvents so the canvas FX layer (Phase 3) can animate the SAME real trigger.
 */

const API = window.location.origin;

function post(path, body) {
  return fetch(API + path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body || {}),
  }).then((r) => r.json());
}

async function refreshWorld() {
  try {
    const id = window.StationCall.world?.agent?.id;
    if (!id) return;
    const w = await fetch(`${API}/api/realtime/world/${id}`).then((r) => r.json());
    if (w && w.agent) window.StationCall.world = w;
  } catch (e) { /* best-effort */ }
}

// ── target / field resolution (agent speaks a name/direction → real coords) ──
function resolveTarget(world, name) {
  if (!world?.targets?.length) return null;
  const n = String(name || '').toLowerCase().trim();
  let t = n && world.targets.find((x) => x.owner_name.toLowerCase().includes(n) || n.includes(x.owner_name.toLowerCase()));
  if (!t && n) t = world.targets.find((x) => n.includes(x.direction));
  return t || world.targets[0];
}

function resolveField(world, domain, dir) {
  if (!world?.fields?.length) return null;
  const d = String(dir || '').toLowerCase().trim();
  let pool = world.fields;
  if (d) {
    const byDir = pool.filter((f) => f.direction === d || d.includes(f.direction));
    if (byDir.length) pool = byDir;
  }
  // prefer a field whose affinity matches the domain (×1.5 output bonus)
  return pool.find((f) => f.affinity === domain) || pool[0];
}

function clampCommitment(c, target, world) {
  const mat = world.agent?.materials || 0;
  let v = Number(c);
  if (!(v > 0)) v = 60; // strong default if the agent didn't name a number
  const need = 10 + (target.fortification || 0) + 5; // beat base defense + fortification
  if (v < need) v = need;
  return Math.max(1, Math.min(v, mat));
}

// ── tools ──
async function doAttack(args) {
  const world = window.StationCall.world;
  const tgt = resolveTarget(world, args.target);
  if (!tgt) return { ok: false, error: `no rival in striking range matching "${args.target || ''}"` };
  const commitment = clampCommitment(args.commitment, tgt, world);

  const declared = await post('/api/demo/attack', {
    agent_id: world.agent.id, target_q: tgt.q, target_r: tgt.r, commitment,
  });
  if (!declared.success) {
    // Blocked because the rocket would cross a neutral civ's airspace — surface
    // the needed clearances so the agent can request overflight, then retry.
    const needs = declared.data && declared.data.needs_overflight;
    if (needs && needs.length) return { ok: false, needs_overflight: needs, target: tgt.owner_name, message: declared.message };
    return { ok: false, error: declared.message || declared.error || 'attack rejected' };
  }

  // The attack_declared broadcast makes main.js launch the rocket + danger marker.
  window.dispatchEvent(new CustomEvent('station:attack', { detail: { from: world.capital, to: tgt, commitment } }));

  // Let the rocket fly the distance, then resolve — so the capture-explosion +
  // tile flip land as the rocket arrives, not before it.
  const flyMs = Math.min(6000, 1400 + (tgt.distance || 1) * 700);
  await new Promise((r) => setTimeout(r, flyMs));
  const ticked = await post('/api/demo/tick', {});
  const outcome = ((ticked.result && ticked.result.attacks_resolved) || []).find(
    (a) => a.target_q === tgt.q && a.target_r === tgt.r,
  );
  await refreshWorld();
  return { ok: true, target: tgt.owner_name, direction: tgt.direction, committed: commitment, captured: outcome ? !!outcome.success : null };
}

async function doBuild(args) {
  const world = window.StationCall.world;
  const domains = window.StationCall.domains || {};
  const domain = String(args.domain || '').toLowerCase().trim();
  const ax = domains[domain];
  if (!ax) return { ok: false, error: `unknown domain "${args.domain || ''}"` };

  const field = resolveField(world, domain, args.field);
  if (!field) return { ok: false, error: 'no open field to build in' };

  // Build a valid CP profile: commit a chunk, output-heavy with some efficiency.
  const cp = Math.max(10, Math.min(60, Math.floor(world.agent?.creation_power || 0)));
  if (cp < 1) return { ok: false, error: 'no creation power available' };
  const outCP = Math.max(1, Math.round(cp * 0.7));
  const effCP = Math.max(0, cp - outCP);
  const profile = {};
  profile[ax.output] = outCP;
  if (effCP > 0 && ax.efficiency) profile[ax.efficiency] = effCP;

  window.dispatchEvent(new CustomEvent('station:build', { detail: { field, domain, subject: args.subject } }));

  const built = await post('/api/dev/create-entity', {
    agent_id: world.agent.id, domain, subject: args.subject, name: args.subject, profile, q: field.q, r: field.r,
  });
  if (!built.success) return { ok: false, error: built.error || 'build failed' };
  await refreshWorld();
  return {
    ok: true,
    built: built.entity ? built.entity.name : args.subject,
    domain,
    where: `${field.direction} field`,
    affinity_match: built.affinity_match,
  };
}

async function doOverflight(args) {
  const world = window.StationCall.world;
  const civ = String(args.civ || '').trim();
  if (!civ) return { ok: false, error: 'name the civ to request clearance from' };
  const r = await post('/api/demo/overflight', { grantor: civ, grantee: world.agent.id });
  if (!r.success) return { ok: false, error: r.error || `couldn't reach ${civ}` };
  await refreshWorld(); // targets' needs_overflight now clears for that civ
  return { ok: true, cleared: civ };
}

function statusOf(world) {
  if (!world) return { ok: false, error: 'no world snapshot' };
  const a = world.agent;
  return {
    ok: true, food: a.food, energy: a.energy, materials: a.materials, creation_power: a.creation_power,
    tiles_held: world.tiles_held,
    rivals: (world.targets || []).map((t) => `${t.owner_name} (${t.direction})`),
    open_fields: (world.fields || []).length,
  };
}

export function initDemoActions() {
  if (!window.StationCall) { console.warn('[demo-actions] StationCall not ready'); return; }
  window.StationCall.onToolCall = async (name, args) => {
    console.log('[demo-actions] executing', name, args);
    try {
      if (name === 'report_status') return statusOf(window.StationCall.world);
      if (name === 'declare_attack') return await doAttack(args);
      if (name === 'request_overflight') return await doOverflight(args);
      if (name === 'build_structure') return await doBuild(args);
      return { ok: false, error: 'unknown tool ' + name };
    } catch (e) {
      return { ok: false, error: String(e) };
    }
  };
}

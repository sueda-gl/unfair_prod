/**
 * Station Zero — Domain registry (the "creation" building block).
 *
 * Every authored entity belongs to ONE domain and is defined by a PROFILE:
 * an allocation of "Creation Power" (CP) across that domain's 4 axes. The
 * axes share one budget — Σ(allocations) = CP committed — so boosting one
 * axis necessarily starves the others (the conservation/tradeoff law).
 *
 * Axes are ROLE-tagged so the tick engine can derive effects generically
 * while names stay flavorful per domain:
 *   - output     -> produces the domain's resource (food/energy/materials/...)
 *   - efficiency -> reduces upkeep
 *   - resilience -> survivability (combat / events) — wired incrementally
 *   - special    -> domain-flavor effect (growth, etc.) — wired incrementally
 *
 * Numbers here are tunable defaults; this file is the single source of truth.
 */

export type AxisRole = 'output' | 'efficiency' | 'resilience' | 'special';
export type OutputResource = 'food' | 'energy' | 'materials' | 'research' | 'force';

export interface Axis {
  key: string;     // stable key used in the profile JSON, e.g. 'yield'
  role: AxisRole;
  label: string;   // display name, e.g. 'Yield'
}

export interface Domain {
  key: string;            // 'agriculture'
  label: string;          // 'Agriculture'
  output: OutputResource; // resource the output axis produces
  axes: Axis[];           // exactly 4, one per role
  baseOutputPerCP: number;    // output units per 1 CP in the output axis
  upkeepFoodPerCP: number;    // base food upkeep per 1 CP committed (before efficiency)
  upkeepEnergyPerCP: number;  // base energy upkeep per 1 CP committed (before efficiency)
  motif: string;          // prompt motif appended for visual consistency
}

// Efficiency can cut up to this fraction of base upkeep at full allocation.
export const MAX_EFFICIENCY_CUT = 0.7;

// ---- Visual style (locked so every generated sprite matches) ----
// Owner refines BASE_STYLE + per-domain motifs later; this is the scaffold.
export const RD_PROMPT_STYLE = 'rd_plus__low_res';
export const RD_SIZE = 48;
export const BASE_STYLE =
  'flat shading, limited palette, bold dark outline, single centered sprite, retro pixel game asset, plain background';

export const DOMAINS: Record<string, Domain> = {
  agriculture: {
    key: 'agriculture', label: 'Agriculture', output: 'food',
    axes: [
      { key: 'yield', role: 'output', label: 'Yield' },
      { key: 'thrift', role: 'efficiency', label: 'Thrift' },
      { key: 'hardiness', role: 'resilience', label: 'Hardiness' },
      { key: 'fertility', role: 'special', label: 'Fertility' },
    ],
    baseOutputPerCP: 1.0, upkeepFoodPerCP: 0.0, upkeepEnergyPerCP: 0.15,
    motif: 'pastoral organic creature, earthy greens and browns',
  },
  energy: {
    key: 'energy', label: 'Energy', output: 'energy',
    axes: [
      { key: 'output', role: 'output', label: 'Output' },
      { key: 'insulation', role: 'efficiency', label: 'Insulation' },
      { key: 'stability', role: 'resilience', label: 'Stability' },
      { key: 'surge', role: 'special', label: 'Surge' },
    ],
    baseOutputPerCP: 1.2, upkeepFoodPerCP: 0.1, upkeepEnergyPerCP: 0.0,
    motif: 'glowing energy reactor, neon blue and cyan, electric',
  },
  industry: {
    key: 'industry', label: 'Industry', output: 'materials',
    axes: [
      { key: 'throughput', role: 'output', label: 'Throughput' },
      { key: 'lean', role: 'efficiency', label: 'Lean' },
      { key: 'durability', role: 'resilience', label: 'Durability' },
      { key: 'precision', role: 'special', label: 'Precision' },
    ],
    baseOutputPerCP: 0.8, upkeepFoodPerCP: 0.1, upkeepEnergyPerCP: 0.2,
    motif: 'mechanical factory machine, metallic grey with gears, industrial',
  },
  science: {
    key: 'science', label: 'Science', output: 'research',
    axes: [
      { key: 'insight', role: 'output', label: 'Insight' },
      { key: 'frugality', role: 'efficiency', label: 'Frugality' },
      { key: 'redundancy', role: 'resilience', label: 'Redundancy' },
      { key: 'breadth', role: 'special', label: 'Breadth' },
    ],
    baseOutputPerCP: 0.5, upkeepFoodPerCP: 0.15, upkeepEnergyPerCP: 0.2,
    motif: 'arcane research lab apparatus, purple and violet, glowing instruments',
  },
  military: {
    key: 'military', label: 'Military', output: 'force',
    axes: [
      { key: 'firepower', role: 'output', label: 'Firepower' },
      { key: 'logistics', role: 'efficiency', label: 'Logistics' },
      { key: 'armor', role: 'resilience', label: 'Armor' },
      { key: 'mobility', role: 'special', label: 'Mobility' },
    ],
    baseOutputPerCP: 1.0, upkeepFoodPerCP: 0.2, upkeepEnergyPerCP: 0.2,
    motif: 'armored war machine, steel and red, weaponized military unit',
  },
};

export function getDomain(key: string): Domain | null {
  return DOMAINS[key] || null;
}

function axisByRole(domain: Domain, role: AxisRole): Axis | undefined {
  return domain.axes.find((a) => a.role === role);
}

export interface DerivedEffects {
  committedCP: number;
  produces_food: number;
  produces_energy: number;
  produces_materials: number;
  produces_research: number;
  produces_force: number;
  upkeep_food: number;
  upkeep_energy: number;
  resilience: number;
}

/**
 * Validate a profile against its domain and derive the entity's mechanical
 * effects. Returns { ok:false, error } when the one rule is violated.
 */
export function validateAndDerive(
  domainKey: string,
  profile: Record<string, number>,
  availableCP: number
): { ok: true; domain: Domain; effects: DerivedEffects; normalized: Record<string, number> }
 | { ok: false; error: string } {
  const domain = getDomain(domainKey);
  if (!domain) return { ok: false, error: `Unknown domain '${domainKey}'. Valid: ${Object.keys(DOMAINS).join(', ')}` };

  const validKeys = new Set(domain.axes.map((a) => a.key));
  const normalized: Record<string, number> = {};
  for (const a of domain.axes) normalized[a.key] = 0;

  for (const [k, v] of Object.entries(profile || {})) {
    if (!validKeys.has(k)) {
      return { ok: false, error: `Axis '${k}' is not in domain '${domainKey}'. Axes: ${[...validKeys].join(', ')}` };
    }
    if (typeof v !== 'number' || !Number.isFinite(v) || v < 0 || !Number.isInteger(v)) {
      return { ok: false, error: `Axis '${k}' must be a non-negative integer (got ${v})` };
    }
    normalized[k] = v;
  }

  const committedCP = Object.values(normalized).reduce((s, n) => s + n, 0);
  if (committedCP <= 0) return { ok: false, error: 'Profile must allocate at least 1 Creation Power total' };
  if (committedCP > availableCP) {
    return { ok: false, error: `Profile commits ${committedCP} CP but only ${availableCP} available` };
  }

  const outA = axisByRole(domain, 'output')!;
  const effA = axisByRole(domain, 'efficiency')!;
  const resA = axisByRole(domain, 'resilience')!;

  const outAlloc = normalized[outA.key];
  const effFrac = normalized[effA.key] / committedCP; // 0..1
  const upkeepMul = 1 - MAX_EFFICIENCY_CUT * effFrac;
  const outVal = Math.round(outAlloc * domain.baseOutputPerCP);

  const effects: DerivedEffects = {
    committedCP,
    produces_food: domain.output === 'food' ? outVal : 0,
    produces_energy: domain.output === 'energy' ? outVal : 0,
    produces_materials: domain.output === 'materials' ? outVal : 0,
    produces_research: domain.output === 'research' ? outVal : 0,
    produces_force: domain.output === 'force' ? outVal : 0,
    upkeep_food: Math.round(committedCP * domain.upkeepFoodPerCP * upkeepMul),
    upkeep_energy: Math.round(committedCP * domain.upkeepEnergyPerCP * upkeepMul),
    resilience: normalized[resA.key],
  };

  return { ok: true, domain, effects, normalized };
}

/** Compose a style-consistent Retro Diffusion prompt for an entity (RD fallback path). */
export function composePrompt(domainKey: string, subject: string): string {
  const domain = getDomain(domainKey);
  const motif = domain ? domain.motif : '';
  return [subject.trim(), motif, BASE_STYLE].filter(Boolean).join(', ');
}

/**
 * For the LOCKED PixelEngine pipeline (game/tools/generate_asset.py): the prompt is
 * just subject + motif (the iso scaffold + magenta bg are added by the script), and
 * each domain references its matching built sprite so new buildings stay on-style.
 */
export const DOMAIN_REF: Record<string, string> = {
  agriculture: 'keep',
  energy: 'reactor',
  industry: 'forge',
  science: 'lab',
  military: 'spire',
};
export function composeSubject(domainKey: string, subject: string): string {
  const domain = getDomain(domainKey);
  return [subject.trim(), domain ? domain.motif : ''].filter(Boolean).join(', ');
}

/**
 * Station Zero economy helpers — the single source of truth for per-tile base
 * yield and territory (expansion) upkeep, shared by the tick processor and the
 * /world economy projection so the two can never drift.
 */
import { GAME_CONSTANTS } from '../types.js';

export interface Yield {
  food: number;
  metal: number;
  energy: number;
}

/**
 * Small passive base yield for an owned tile, keyed to its affinity (the Civ
 * "grassland floor" — entities are the real economy, this is just an onboarding
 * trickle). Unknown/missing affinities fall back to the neutral 'none' yield.
 */
export function baseYield(affinity: string | null | undefined): Yield {
  const table = GAME_CONSTANTS.BASE_YIELD;
  const y = table[affinity || 'none'] || table.none || {};
  return { food: y.food || 0, metal: y.metal || 0, energy: y.energy || 0 };
}

/**
 * Territory (expansion) upkeep in energy — the Civ-style "wide costs maintenance"
 * brake. The first FREE_TERRITORY_TILES tiles are free; every tile beyond costs
 * TERRITORY_UPKEEP_ENERGY energy/tick. Paid in tick STEP 3.5 as a mandatory,
 * non-dormable cost (structures sleep to cover it; land is never lost to it).
 */
export function territoryUpkeepEnergy(tileCount: number): number {
  const over = Math.max(0, tileCount - GAME_CONSTANTS.FREE_TERRITORY_TILES);
  return over * GAME_CONSTANTS.TERRITORY_UPKEEP_ENERGY;
}

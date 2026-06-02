/**
 * CLAWQUEST Tick Processor
 * 
 * Handles periodic game updates:
 * 1. Resource production - Tiles generate food/metal based on terrain
 * 2. Upkeep deduction - 3 food per tile per tick
 * 3. Attack resolution - Pending attacks resolve
 * 4. Starvation handling - Agents who can't pay upkeep lose tiles
 * 5. Trade expiration - Expire old trade proposals
 */

import db from '../db/database.js';
import type { Agent, Tile, Attack, GameState } from '../types.js';
import { GAME_CONSTANTS } from '../types.js';
import { broadcastGameEvent, broadcastTileUpdate } from '../game/broadcast.js';
import { notifyTerritoryLost } from '../webhooks/notify.js';
import { clearCapitalIfLost, getNeighbors } from '../game/actions.js';
import { baseYield, territoryUpkeepEnergy } from '../game/economy.js';

// =============================================================================
// TYPES
// =============================================================================

interface TickResult {
  tick_number: number;
  resources_produced: {
    agent_id: string;
    food: number;
    metal: number;
  }[];
  attacks_resolved: {
    attack_id: number;
    attacker_id: string;
    defender_id: string;
    target_q: number;
    target_r: number;
    success: boolean;
  }[];
  trades_expired: number;
}

// =============================================================================
// HELPER FUNCTIONS
// =============================================================================

function getGameState(): GameState {
  return db.prepare('SELECT * FROM game_state WHERE id = 1').get() as GameState;
}

function getAllAgents(): Agent[] {
  return db.prepare('SELECT * FROM agents').all() as Agent[];
}

function getAgentTiles(agentId: string): Tile[] {
  return db.prepare('SELECT * FROM tiles WHERE owner_id = ?').all(agentId) as Tile[];
}

function getPendingAttacksToResolve(): (Attack & { defender_id: string | null })[] {
  // Get pending attacks where resolves_at has passed
  return db.prepare(`
    SELECT a.*, t.owner_id as defender_id
    FROM attacks a
    JOIN tiles t ON a.target_q = t.q AND a.target_r = t.r
    WHERE a.status = 'pending' AND a.resolves_at <= datetime('now')
  `).all() as (Attack & { defender_id: string | null })[];
}

function getTile(q: number, r: number): Tile | null {
  return db.prepare('SELECT * FROM tiles WHERE q = ? AND r = ?').get(q, r) as Tile | undefined || null;
}

function getAgent(agentId: string): Agent | null {
  return db.prepare('SELECT * FROM agents WHERE id = ?').get(agentId) as Agent | undefined || null;
}

function logEvent(actorId: string | null, type: string, description: string, data?: object) {
  db.prepare(`
    INSERT INTO events (type, actor_id, description, data)
    VALUES (?, ?, ?, ?)
  `).run(type, actorId, description, data ? JSON.stringify(data) : null);
  
  broadcastGameEvent({
    type,
    description,
    actor_id: actorId,
    data,
  });
}

// =============================================================================
// TICK PROCESSING
// =============================================================================

/**
 * Process a single game tick
 */
export function processTick(): TickResult {
  const gameState = getGameState();
  const newTickNumber = gameState.current_tick + 1;
  
  console.log(`[Tick] Processing tick ${newTickNumber}...`);
  
  const result: TickResult = {
    tick_number: newTickNumber,
    resources_produced: [],
    attacks_resolved: [],
    trades_expired: 0,
  };
  
  // Use a transaction for atomicity
  const processTickTransaction = db.transaction(() => {
    // ==========================================================================
    // STEP 1: Resolve pending attacks
    // ==========================================================================
    const attacksToResolve = getPendingAttacksToResolve();
    
    for (const attack of attacksToResolve) {
      const tile = getTile(attack.target_q, attack.target_r);
      if (!tile) {
        // Tile doesn't exist (shouldn't happen)
        db.prepare('UPDATE attacks SET status = ? WHERE id = ?').run('resolved', attack.id);
        continue;
      }
      
      const attacker = getAgent(attack.attacker_id);
      const attackerName = attacker?.display_name || 'Unknown';

      // ---- Combat: military units modify both defense and offense ----
      // Defense bonus: non-dormant military units GARRISONED on the target tile
      // contribute (force + resilience) on top of base tile defense + fortification.
      const garrison = db.prepare(
        `SELECT COALESCE(SUM(produces_force),0) as force, COALESCE(SUM(resilience),0) as resilience
         FROM entities WHERE q = ? AND r = ? AND dormant = 0 AND produces_force > 0`
      ).get(attack.target_q, attack.target_r) as { force: number; resilience: number };
      const militaryDefense = garrison.force + garrison.resilience;
      const baseDefense = GAME_CONSTANTS.BASE_TILE_DEFENSE + tile.fortification;
      const defense = baseDefense + militaryDefense;

      // Offense bonus: the attacker's non-dormant military units sitting on any of
      // the 6 tiles ADJACENT to the target add their force to the commitment.
      const neighbors = getNeighbors(attack.target_q, attack.target_r);
      let militaryAttack = 0;
      for (const n of neighbors) {
        const adj = db.prepare(
          `SELECT COALESCE(SUM(produces_force),0) as force
           FROM entities WHERE owner_id = ? AND q = ? AND r = ? AND dormant = 0 AND produces_force > 0`
        ).get(attack.attacker_id, n.q, n.r) as { force: number };
        militaryAttack += adj.force;
      }
      const effectiveAttack = attack.commitment + militaryAttack;

      // TODO: combat attrition — for v1, military entities are persistent and are
      // neither consumed nor damaged in combat (attrition is a later knob).
      const attackSuccess = effectiveAttack > defense;
      
      if (attackSuccess) {
        // Attacker wins - transfer tile ownership
        const previousOwner = tile.owner_id;
        const defenderName = previousOwner ? (getAgent(previousOwner)?.display_name || 'Unknown') : 'Nobody';
        
        db.prepare(`
          UPDATE tiles SET owner_id = ?, fortification = 0 WHERE q = ? AND r = ?
        `).run(attack.attacker_id, attack.target_q, attack.target_r);
        
        // Log event
        logEvent(attack.attacker_id, 'attack_success', 
          `${attackerName} captured (${attack.target_q}, ${attack.target_r}) from ${defenderName}`, {
            attacker: attackerName,
            defender: defenderName,
            tile: { q: attack.target_q, r: attack.target_r },
            commitment: attack.commitment,
            military_attack: militaryAttack,
            effective_attack: effectiveAttack,
            base_defense: baseDefense,
            military_defense: militaryDefense,
            defense,
          });

        // Broadcast tile update
        broadcastTileUpdate({
          q: attack.target_q,
          r: attack.target_r,
          terrain: tile.terrain,
          affinity: tile.affinity,
          owner_id: attack.attacker_id,
          owner_name: attackerName,
          fortification: 0,
        });
        
        // Notify defender they lost territory (async)
        if (previousOwner) {
          clearCapitalIfLost(previousOwner, attack.target_q, attack.target_r);
          notifyTerritoryLost(previousOwner, attackerName, attack.target_q, attack.target_r)
            .catch(err => console.error('[Webhook] Failed to notify territory loss:', err));
        }
        
        result.attacks_resolved.push({
          attack_id: attack.id,
          attacker_id: attack.attacker_id,
          defender_id: previousOwner || '',
          target_q: attack.target_q,
          target_r: attack.target_r,
          success: true,
        });
      } else {
        // Defender wins - attack fails
        const defenderName = attack.defender_id ? (getAgent(attack.defender_id)?.display_name || 'Unknown') : 'Nobody';
        
        logEvent(attack.attacker_id, 'attack_failed', 
          `${attackerName}'s attack on (${attack.target_q}, ${attack.target_r}) failed. ${defenderName} defended successfully.`, {
            attacker: attackerName,
            defender: defenderName,
            tile: { q: attack.target_q, r: attack.target_r },
            commitment: attack.commitment,
            military_attack: militaryAttack,
            effective_attack: effectiveAttack,
            base_defense: baseDefense,
            military_defense: militaryDefense,
            defense,
          });

        result.attacks_resolved.push({
          attack_id: attack.id,
          attacker_id: attack.attacker_id,
          defender_id: attack.defender_id || '',
          target_q: attack.target_q,
          target_r: attack.target_r,
          success: false,
        });
      }
      
      // Mark attack as resolved
      db.prepare('UPDATE attacks SET status = ? WHERE id = ?').run('resolved', attack.id);
    }
    
    // ==========================================================================
    // STEP 2: Resource production
    // ==========================================================================
    const agents = getAllAgents();
    
    for (const agent of agents) {
      const tiles = getAgentTiles(agent.id);
      let totalFood = 0;
      let totalMetal = 0;
      let totalEnergy = 0;

      for (const tile of tiles) {
        const by = baseYield(tile.affinity);
        totalFood += by.food;
        totalMetal += by.metal;
        totalEnergy += by.energy;
      }

      // Entity production — agent-authored structures (exclude dormant ones).
      const entityProd = db.prepare(
        'SELECT COALESCE(SUM(produces_food),0) as food, COALESCE(SUM(produces_metal),0) as metal, COALESCE(SUM(produces_energy),0) as energy FROM entities WHERE owner_id = ? AND dormant = 0'
      ).get(agent.id) as { food: number; metal: number; energy: number };
      totalFood += entityProd.food;
      totalMetal += entityProd.metal;
      totalEnergy += entityProd.energy;

      if (totalFood > 0 || totalMetal > 0 || totalEnergy > 0) {
        db.prepare('UPDATE agents SET food = food + ?, metal = metal + ?, energy = energy + ? WHERE id = ?')
          .run(totalFood, totalMetal, totalEnergy, agent.id);

        result.resources_produced.push({
          agent_id: agent.id,
          food: totalFood,
          metal: totalMetal,
        });
      }

      // Regen Creation Power: flat base + research output of the agent's
      // non-dormant Science entities (Science fuels future creation).
      const research = db.prepare(
        'SELECT COALESCE(SUM(produces_research),0) as research FROM entities WHERE owner_id = ? AND dormant = 0'
      ).get(agent.id) as { research: number };
      db.prepare('UPDATE agents SET creation_power = creation_power + ? WHERE id = ?')
        .run(GAME_CONSTANTS.CP_REGEN_PER_TICK + research.research, agent.id);
    }
    
    // ==========================================================================
    // STEP 3 (RETIRED): the legacy per-tile food tax + starvation tile-loss is
    // gone. Bare tiles cost no food upkeep and are lost only to combat. The sole
    // carrying-capacity tax is structure + territory upkeep in STEP 3.5 below.
    // ==========================================================================

    // ==========================================================================
    // STEP 3.5: Structure + territory upkeep + dormancy (carrying capacity)
    // ==========================================================================
    for (const agent of agents) {
      // reset: wake all domain structures, then dorm down to affordability (auto-recovery each tick)
      db.prepare("UPDATE entities SET dormant = 0 WHERE owner_id = ? AND domain IS NOT NULL").run(agent.id);
      const cur = getAgent(agent.id); if (!cur) continue;
      // Territory (expansion) upkeep: a mandatory, non-dormable energy cost for
      // holding land beyond the free allowance — folded into reqE so structures
      // get slept to cover it (land is never lost to it).
      const tc = db.prepare("SELECT COUNT(*) as c FROM tiles WHERE owner_id = ?").get(agent.id) as { c: number };
      const territoryE = territoryUpkeepEnergy(tc.c);
      let active = db.prepare("SELECT id, upkeep_food, upkeep_energy FROM entities WHERE owner_id = ? AND domain IS NOT NULL ORDER BY id ASC").all(agent.id) as {id:number;upkeep_food:number;upkeep_energy:number}[];
      const sumF = (a:{upkeep_food:number}[]) => a.reduce((s,e)=>s+(e.upkeep_food||0),0);
      const sumE = (a:{upkeep_energy:number}[]) => a.reduce((s,e)=>s+(e.upkeep_energy||0),0);
      let reqF = sumF(active), reqE = sumE(active) + territoryE;
      const dormed:number[] = [];
      while ((cur.food < reqF || cur.energy < reqE) && active.length > 0) {
        // Only dorm structures that actually CONSUME upkeep — dorming a zero-upkeep
        // unit (e.g. a Military striker) relieves no deficit and would needlessly
        // disable it. Among consumers, dorm the newest (highest id) first.
        const consumers = active.filter(e => (e.upkeep_food || 0) > 0 || (e.upkeep_energy || 0) > 0);
        if (consumers.length === 0) break;
        let victim = consumers[0]; for (const e of consumers) if (e.id > victim.id) victim = e;
        db.prepare("UPDATE entities SET dormant = 1 WHERE id = ?").run(victim.id);
        active = active.filter(e => e.id !== victim.id);
        dormed.push(victim.id);
        reqF = sumF(active); reqE = sumE(active) + territoryE;
      }
      if (reqF > 0 || reqE > 0) db.prepare("UPDATE agents SET food = MAX(0, food - ?), energy = MAX(0, energy - ?) WHERE id = ?").run(reqF, reqE, agent.id);
      for (const id of dormed) logEvent(agent.id, 'dormancy', `${cur.display_name}'s structure #${id} went dormant (insufficient upkeep)`, { entity_id: id });
    }

    // ==========================================================================
    // STEP 4: Expire old trades
    // ==========================================================================
    const expireResult = db.prepare(`
      UPDATE trades SET status = 'expired' 
      WHERE status = 'pending' AND expires_at <= datetime('now')
    `).run();
    
    result.trades_expired = expireResult.changes;
    
    // ==========================================================================
    // STEP 5: Update game state
    // ==========================================================================
    db.prepare(`
      UPDATE game_state 
      SET current_tick = ?, last_tick_at = datetime('now')
      WHERE id = 1
    `).run(newTickNumber);
    
    // Log tick event
    logEvent(null, 'tick', `Game tick ${newTickNumber} processed`, {
      tick: newTickNumber,
      attacks_resolved: result.attacks_resolved.length,
    });
  });
  
  // Execute the transaction
  processTickTransaction();
  
  console.log(`[Tick] Tick ${newTickNumber} complete:`);
  console.log(`  - Resources produced for ${result.resources_produced.length} agents`);
  console.log(`  - ${result.attacks_resolved.length} attacks resolved`);
  console.log(`  - ${result.trades_expired} trades expired`);
  
  return result;
}

/**
 * Check if a tick should be processed based on time elapsed
 */
export function shouldProcessTick(): boolean {
  const gameState = getGameState();
  
  if (!gameState.last_tick_at) {
    return true;
  }
  
  const lastTickTime = new Date(gameState.last_tick_at).getTime();
  const now = Date.now();
  const hoursSinceLastTick = (now - lastTickTime) / (1000 * 60 * 60);
  
  return hoursSinceLastTick >= gameState.tick_interval_hours;
}

/**
 * Get time until next tick (in milliseconds)
 */
export function getTimeUntilNextTick(): number {
  const gameState = getGameState();
  
  if (!gameState.last_tick_at) {
    return 0;
  }
  
  const lastTickTime = new Date(gameState.last_tick_at).getTime();
  const tickIntervalMs = gameState.tick_interval_hours * 60 * 60 * 1000;
  const nextTickTime = lastTickTime + tickIntervalMs;
  
  return Math.max(0, nextTickTime - Date.now());
}

/**
 * Get next tick timestamp as ISO string
 */
export function getNextTickAt(): string | null {
  const gameState = getGameState();
  
  if (!gameState.last_tick_at) {
    return null;
  }
  
  const lastTickTime = new Date(gameState.last_tick_at).getTime();
  const tickIntervalMs = gameState.tick_interval_hours * 60 * 60 * 1000;
  const nextTickTime = new Date(lastTickTime + tickIntervalMs);
  
  return nextTickTime.toISOString();
}

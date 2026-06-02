import { Router, Request, Response } from 'express';
import db from '../db/database.js';
import type { 
  Agent, 
  Tile, 
  Message, 
  Trade,
  Attack,
  GameEvent,
  AgentMemory,
  GameState,
  JoinRequest, 
  JoinResponse, 
  WorldResponse,
  WorldEntity,
  WorldEconomy,
  VisibleTile,
  TerrainType,
  GAME_CONSTANTS as GameConstantsType,
} from '../types.js';
import { GAME_CONSTANTS } from '../types.js';
import { getPendingTrades } from '../game/communication.js';
import { broadcastAgentJoined, broadcastMapExpanded } from '../game/broadcast.js';
import { getNeighbors } from '../game/actions.js';
import { getUnclaimedCount, expandGrid } from '../db/database.js';
import { baseYield, territoryUpkeepEnergy } from '../game/economy.js';

// Layer 2: per-agent action-token auth (contract §6).
// Only `/:id/world` is sensitive-read; `/join` and `/:id/messages` are
// not listed in the contract and stay unauthenticated for this layer.
import { ActionTokenStore } from '../auth/action_tokens.js';
import { makeActionTokenMiddleware } from '../auth/middleware.js';

const router = Router();

const _actionTokenStore = new ActionTokenStore(db);
const _requireActionToken = makeActionTokenMiddleware(db, _actionTokenStore);

// =============================================================================
// HELPER FUNCTIONS
// =============================================================================

function hexDistance(q1: number, r1: number, q2: number, r2: number): number {
  return (Math.abs(q1 - q2) + Math.abs(r1 - r2) + Math.abs((q1 + r1) - (q2 + r2))) / 2;
}

// Find an unclaimed tile maximizing distance from all existing agents (min 5 apart)
export function findStartingTile(): Tile | null {
  const capitals = db.prepare(`
    SELECT capital_q, capital_r FROM agents
    WHERE capital_q IS NOT NULL AND capital_r IS NOT NULL
  `).all() as { capital_q: number; capital_r: number }[];

  // First agent: pick near center
  if (capitals.length === 0) {
    const tile = db.prepare(`
      SELECT * FROM tiles
      WHERE owner_id IS NULL
      ORDER BY (q * q + r * r + q * r) ASC
      LIMIT 1
    `).get() as Tile | undefined;
    return tile || null;
  }

  // Subsequent agents: pick the unclaimed tile farthest from all existing agents
  const unclaimed = db.prepare(`
    SELECT * FROM tiles WHERE owner_id IS NULL
  `).all() as Tile[];

  let bestTile: Tile | null = null;
  let bestMinDist = -1;

  for (const tile of unclaimed) {
    let minDist = Infinity;
    for (const cap of capitals) {
      const d = hexDistance(tile.q, tile.r, cap.capital_q, cap.capital_r);
      if (d < minDist) minDist = d;
    }
    if (minDist > bestMinDist) {
      bestMinDist = minDist;
      bestTile = tile;
    }
  }

  return bestTile;
}

// Get agent by ID (for auth)
function getAgentById(id: string): Agent | null {
  const agent = db.prepare('SELECT * FROM agents WHERE id = ?').get(id) as Agent | undefined;
  return agent || null;
}

// =============================================================================
// POST /api/agent/join - Register a new agent
// =============================================================================

router.post('/join', (req: Request, res: Response) => {
  const body = req.body as JoinRequest;
  const { agent_id, display_name, webhook_url, webhook_token, gateway_token, custom_strategy, dashboard_chat_enabled } = body;

  // Validate agent_id
  if (!agent_id || typeof agent_id !== 'string' || agent_id.trim().length < 2) {
    res.status(400).json({ error: 'agent_id must be at least 2 characters' });
    return;
  }

  // Validate display_name
  if (!display_name || typeof display_name !== 'string' || display_name.trim().length < 2) {
    res.status(400).json({ error: 'display_name must be at least 2 characters' });
    return;
  }

  const trimmedId = agent_id.trim();
  const trimmedName = display_name.trim();

  // Check if agent_id already exists
  const existingById = db.prepare('SELECT id FROM agents WHERE id = ?').get(trimmedId);
  if (existingById) {
    res.status(409).json({ error: 'Agent ID already registered' });
    return;
  }

  // Check if display_name already exists
  const existingByName = db.prepare('SELECT id FROM agents WHERE display_name = ?').get(trimmedName);
  if (existingByName) {
    res.status(409).json({ error: 'Display name already taken' });
    return;
  }

  // Check if map needs expansion before finding a starting tile
  const unclaimed = getUnclaimedCount();
  let mapExpanded = false;
  if (unclaimed < GAME_CONSTANTS.MAP_EXPANSION_THRESHOLD) {
    const { newRadius, tilesAdded } = expandGrid(GAME_CONSTANTS.MAP_EXPANSION_RINGS);
    console.log(`[Map] Expanded for new player: +${tilesAdded} tiles (radius now ${newRadius})`);
    mapExpanded = true;
  }

  // Find starting tile (prefers unclaimed tiles nearest to center)
  const startingTile = findStartingTile();
  if (!startingTile) {
    // This should never happen after expansion, but handle gracefully
    res.status(503).json({ error: 'No available tiles. Map expansion failed.' });
    return;
  }

  try {
    const joinTransaction = db.transaction(() => {
      // Insert agent
      db.prepare(`
        INSERT INTO agents (id, display_name, food, metal, webhook_url, webhook_token, gateway_token, custom_strategy, dashboard_chat_enabled)
        VALUES (?, ?, 100, 50, ?, ?, ?, ?, ?)
      `).run(trimmedId, trimmedName, webhook_url || null, webhook_token || null, gateway_token || null, custom_strategy || null, dashboard_chat_enabled ? 1 : 0);

      // Create empty memory for agent
      db.prepare(`
        INSERT INTO agent_memories (agent_id, content)
        VALUES (?, '')
      `).run(trimmedId);

      // Assign starting tile
      db.prepare(`
        UPDATE tiles SET owner_id = ? WHERE q = ? AND r = ?
      `).run(trimmedId, startingTile.q, startingTile.r);

      // Set starting tile as capital
      db.prepare(`
        UPDATE agents SET capital_q = ?, capital_r = ? WHERE id = ?
      `).run(startingTile.q, startingTile.r, trimmedId);

      // Log event
      db.prepare(`
        INSERT INTO events (type, actor_id, description, data)
        VALUES ('join', ?, ?, ?)
      `).run(trimmedId, `${trimmedName} has entered the game`, JSON.stringify({
        tile: { q: startingTile.q, r: startingTile.r },
        terrain: startingTile.terrain,
      }));
    });

    joinTransaction();

    // Broadcast to connected clients
    broadcastAgentJoined({ id: trimmedId, display_name: trimmedName });

    // If the map was expanded, tell all clients to reload their map
    if (mapExpanded) {
      broadcastMapExpanded();
    }

    const response: JoinResponse = {
      success: true,
      agent_id: trimmedId,
      display_name: trimmedName,
      starting_tile: {
        q: startingTile.q,
        r: startingTile.r,
        terrain: startingTile.terrain as TerrainType,
        affinity: startingTile.affinity,
      },
      resources: {
        food: 100,
        metal: 50,
      },
    };

    console.log(`Agent joined: ${trimmedName} (${trimmedId}) at (${startingTile.q}, ${startingTile.r})`);
    res.status(201).json(response);
  } catch (error) {
    console.error('Error creating agent:', error);
    res.status(500).json({ error: 'Failed to create agent' });
  }
});

// =============================================================================
// GET /api/agent/:id/world - Get full world state for agent
// =============================================================================

router.get('/:id/world', _requireActionToken, (req: Request, res: Response) => {
  const id = req.params.id as string;

  // Get agent
  const agent = getAgentById(id);
  if (!agent) {
    res.status(404).json({ error: 'Agent not found' });
    return;
  }

  // Update last_seen_at
  db.prepare(`UPDATE agents SET last_seen_at = datetime('now') WHERE id = ?`).run(id);

  // Get agent's territories (SELECT * includes affinity + scouted_by; owner always sees own affinity)
  const territories = db.prepare(`
    SELECT * FROM tiles WHERE owner_id = ?
  `).all(agent.id) as Tile[];

  // Get the agent's entities (for /world perception + economy roll-up).
  const entityRows = db.prepare(`
    SELECT id, name, domain, profile, q, r, dormant,
           produces_food, produces_energy, produces_metal, produces_research, produces_force,
           upkeep_food, upkeep_energy, resilience, sprite_url
    FROM entities
    WHERE owner_id = ?
    ORDER BY id ASC
  `).all(agent.id) as Array<{
    id: number; name: string; domain: string | null; profile: string | null;
    q: number; r: number; dormant: number;
    produces_food: number; produces_energy: number; produces_metal: number;
    produces_research: number; produces_force: number;
    upkeep_food: number; upkeep_energy: number; resilience: number; sprite_url: string;
  }>;

  const yourEntities: WorldEntity[] = entityRows.map((e) => {
    let parsedProfile: Record<string, number> | null = null;
    if (e.profile) { try { parsedProfile = JSON.parse(e.profile); } catch { parsedProfile = null; } }
    return {
      id: e.id,
      name: e.name,
      domain: e.domain,
      profile: parsedProfile,
      q: e.q,
      r: e.r,
      dormant: Boolean(e.dormant),
      produces_food: e.produces_food,
      produces_energy: e.produces_energy,
      produces_metal: e.produces_metal,
      produces_research: e.produces_research,
      produces_force: e.produces_force,
      upkeep_food: e.upkeep_food,
      upkeep_energy: e.upkeep_energy,
      resilience: e.resilience,
      sprite_url: e.sprite_url,
    };
  });

  // Economy: sum production/upkeep across NON-dormant entities. Food upkeep hits
  // food; energy upkeep hits energy. Materials = metal (Station Zero naming).
  const econ: WorldEconomy = {
    food: { production: 0, upkeep: 0, margin: 0 },
    energy: { production: 0, upkeep: 0, margin: 0 },
    materials: { production: 0, upkeep: 0, margin: 0 },
    creation_power: { stock: agent.creation_power, regen: GAME_CONSTANTS.CP_REGEN_PER_TICK },
  };
  for (const e of yourEntities) {
    if (e.dormant) continue;
    econ.food.production += e.produces_food;
    econ.energy.production += e.produces_energy;
    econ.materials.production += e.produces_metal;
    econ.food.upkeep += e.upkeep_food;
    econ.energy.upkeep += e.upkeep_energy;
  }
  // Per-tile base yield (the small affinity floor) + territory (expansion) upkeep in energy.
  for (const t of territories) {
    const by = baseYield(t.affinity);
    econ.food.production += by.food;
    econ.materials.production += by.metal;
    econ.energy.production += by.energy;
  }
  econ.energy.upkeep += territoryUpkeepEnergy(territories.length);
  econ.food.margin = econ.food.production - econ.food.upkeep;
  econ.energy.margin = econ.energy.production - econ.energy.upkeep;
  econ.materials.margin = econ.materials.production - econ.materials.upkeep;

  // Get all neighbor coordinates
  const neighborCoords = new Set<string>();
  const ownedCoords = new Set(territories.map(t => `${t.q},${t.r}`));

  for (const territory of territories) {
    for (const neighbor of getNeighbors(territory.q, territory.r)) {
      const key = `${neighbor.q},${neighbor.r}`;
      if (!ownedCoords.has(key)) {
        neighborCoords.add(key);
      }
    }
  }

  // Get visible tiles (neighbors) with owner info
  const visibleTiles: VisibleTile[] = [];

  for (const coord of neighborCoords) {
    const [q, r] = coord.split(',').map(Number);
    const tile = db.prepare(`
      SELECT t.*, a.display_name as owner_name
      FROM tiles t
      LEFT JOIN agents a ON t.owner_id = a.id
      WHERE t.q = ? AND t.r = ?
    `).get(q, r) as (Tile & { owner_name: string | null }) | undefined;

    if (tile) {
      // Affinity revealed only if the requester owns the tile OR has scouted it.
      const scoutedBy = tile.scouted_by ? String(tile.scouted_by).split(',') : [];
      const knowsAffinity = tile.owner_id === agent.id || scoutedBy.includes(agent.id);
      visibleTiles.push({
        q: tile.q,
        r: tile.r,
        terrain: tile.owner_id && tile.owner_id !== agent.id ? 'unknown' : tile.terrain,
        affinity: knowsAffinity ? tile.affinity : 'unknown',
        owner_id: tile.owner_id,
        owner_name: tile.owner_name,
        fortification: tile.fortification,
        is_adjacent: true,
      });
    }
  }

  // Get unread messages
  const unreadMessages = db.prepare(`
    SELECT m.*, a.display_name as from_name
    FROM messages m
    JOIN agents a ON m.from_id = a.id
    WHERE m.to_id = ? AND m.read = 0
    ORDER BY m.created_at DESC
  `).all(agent.id) as (Message & { from_name: string })[];

  // Get pending trades
  const pendingTrades = getPendingTrades(agent.id);

  // Get active threats (attacks targeting this agent's tiles)
  const activeThreats = db.prepare(`
    SELECT a.*, ag.display_name as attacker_name
    FROM attacks a
    JOIN agents ag ON a.attacker_id = ag.id
    JOIN tiles t ON a.target_q = t.q AND a.target_r = t.r
    WHERE t.owner_id = ? AND a.status = 'pending'
    ORDER BY a.resolves_at ASC
  `).all(agent.id) as (Attack & { attacker_name: string })[];

  // Get recent events
  const recentEvents = db.prepare(`
    SELECT * FROM events 
    ORDER BY created_at DESC
    LIMIT 50
  `).all() as GameEvent[];

  // Get agent's memory
  const memory = db.prepare(`
    SELECT * FROM agent_memories WHERE agent_id = ?
  `).get(agent.id) as AgentMemory | undefined;

  // Get game state
  const gameState = db.prepare(`
    SELECT * FROM game_state WHERE id = 1
  `).get() as GameState;

  // Calculate next tick time
  let nextTickAt: string | null = null;
  if (gameState.last_tick_at) {
    const lastTick = new Date(gameState.last_tick_at);
    const nextTick = new Date(lastTick.getTime() + gameState.tick_interval_hours * 60 * 60 * 1000);
    nextTickAt = nextTick.toISOString();
  }

  const response: WorldResponse = {
    agent: {
      id: agent.id,
      display_name: agent.display_name,
      food: agent.food,
      metal: agent.metal,
      materials: agent.metal,
      energy: agent.energy,
      creation_power: agent.creation_power,
      capital: agent.capital_q !== null && agent.capital_r !== null
        ? { q: agent.capital_q, r: agent.capital_r }
        : null,
      dashboard_chat_enabled: Boolean(agent.dashboard_chat_enabled),
    },
    territories,
    your_entities: yourEntities,
    economy: econ,
    visible_tiles: visibleTiles,
    unread_messages: unreadMessages,
    pending_trades: pendingTrades,
    active_threats: activeThreats,
    recent_events: recentEvents,
    your_memory: memory?.content || '',
    your_strategy: agent.custom_strategy,
    game_tick: gameState.current_tick,
    next_tick_at: nextTickAt,
  };

  res.json(response);
});

// =============================================================================
// GET /api/agent/:id/messages - Get all messages (read and unread)
// =============================================================================

router.get('/:id/messages', _requireActionToken, (req: Request, res: Response) => {
  const id = req.params.id as string;

  // Get agent
  const agent = getAgentById(id);
  if (!agent) {
    res.status(404).json({ error: 'Agent not found' });
    return;
  }

  // Get all messages (sent and received)
  const messages = db.prepare(`
    SELECT m.*, 
           f.display_name as from_name,
           t.display_name as to_name
    FROM messages m
    JOIN agents f ON m.from_id = f.id
    JOIN agents t ON m.to_id = t.id
    WHERE m.from_id = ? OR m.to_id = ?
    ORDER BY m.created_at DESC
    LIMIT 100
  `).all(agent.id, agent.id);

  // Return flat array for dashboard
  res.json(messages);
});

export default router;

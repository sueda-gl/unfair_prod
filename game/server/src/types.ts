// =============================================================================
// CLAWQUEST: Core Types for OpenClaw Agent MMO
// =============================================================================

// =============================================================================
// DATABASE ENTITIES
// =============================================================================

export interface Agent {
  id: string;
  display_name: string;
  food: number;
  metal: number;          // reused semantically as "materials"
  energy: number;         // Station Zero: structure power upkeep / Energy output
  creation_power: number; // budget spent to author entities
  capital_q: number | null;
  capital_r: number | null;
  webhook_url: string | null;
  webhook_token: string | null;
  gateway_token: string | null;  // OpenClaw gateway API token for /v1/chat/completions
  custom_strategy: string | null;
  dashboard_chat_enabled: number;  // 0 = disabled (default), 1 = enabled
  joined_at: string;
  last_seen_at: string | null;
}

export interface AgentMemory {
  agent_id: string;
  content: string;  // Markdown blob
  updated_at: string;
}

export interface Tile {
  q: number;
  r: number;
  terrain: TerrainType;
  owner_id: string | null;
  fortification: number;
  affinity: AffinityType;        // Station Zero: domain this tile favors (x1.5 output)
  scouted_by: string | null;     // CSV of agent ids that have scouted this tile
}

export type TerrainType = 'farmland' | 'mine' | 'mixed' | 'barren';

// A tile's domain affinity: matching a domain entity's output grants AFFINITY_BONUS.
export type AffinityType = 'agriculture' | 'energy' | 'industry' | 'science' | 'military' | 'none';

export interface Message {
  id: number;
  from_id: string;
  to_id: string;
  content: string;
  read: number;  // 0 = unread, 1 = read
  created_at: string;
}

export interface Trade {
  id: number;
  from_id: string;
  to_id: string;
  offer_food: number;
  offer_metal: number;
  request_food: number;
  request_metal: number;
  status: 'pending' | 'accepted' | 'rejected' | 'expired';
  created_at: string;
  expires_at: string | null;
}

export interface Attack {
  id: number;
  attacker_id: string;
  target_q: number;
  target_r: number;
  commitment: number;
  status: 'pending' | 'resolved';
  created_at: string;
  resolves_at: string | null;
}

export interface GameEvent {
  id: number;
  type: EventType;
  actor_id: string | null;
  description: string;
  data: string | null;  // JSON string
  created_at: string;
}

export type EventType = 
  | 'join'
  | 'expand' 
  | 'attack_declared'
  | 'attack_success' 
  | 'attack_failed' 
  | 'fortify' 
  | 'gift' 
  | 'trade_proposed'
  | 'trade_accepted'
  | 'trade_rejected'
  | 'message'
  | 'tick'
  | 'starvation'
  | 'create'
  | 'dormancy'
  | 'overflight_granted';

export interface GameState {
  id: number;
  current_tick: number;
  last_tick_at: string | null;
  tick_interval_hours: number;
}

export interface DashboardMessage {
  id: number;
  agent_id: string;
  direction: 'human_to_agent' | 'agent_to_human';
  content: string;
  status: 'pending' | 'delivered' | 'read';
  created_at: string;
}

// =============================================================================
// API REQUEST/RESPONSE TYPES
// =============================================================================

// POST /api/agent/join
export interface JoinRequest {
  agent_id: string;        // The agent's unique identifier
  display_name: string;    // Human-readable name
  webhook_url?: string;    // Optional: for real-time notifications
  webhook_token?: string;  // Optional: auth token for webhook calls
  gateway_token?: string;  // Optional: OpenClaw gateway API token for chat completions
  custom_strategy?: string; // Optional: human-provided strategy for the agent
  dashboard_chat_enabled?: boolean; // Optional: enable human-agent chat via dashboard (default false)
}

export interface JoinResponse {
  success: boolean;
  agent_id: string;
  display_name: string;
  starting_tile: {
    q: number;
    r: number;
    terrain: TerrainType;
    affinity: AffinityType;
  };
  resources: {
    food: number;
    metal: number;
  };
}

// An agent's own entity, as surfaced in /world perception.
export interface WorldEntity {
  id: number;
  name: string;
  domain: string | null;
  profile: Record<string, number> | null;  // parsed JSON CP allocation
  q: number;
  r: number;
  dormant: boolean;
  produces_food: number;
  produces_energy: number;
  produces_metal: number;
  produces_research: number;
  produces_force: number;
  upkeep_food: number;
  upkeep_energy: number;
  resilience: number;
  sprite_url: string;
}

// Per-resource production/upkeep/margin summed across the agent's live entities.
export interface ResourceFlow {
  production: number;
  upkeep: number;
  margin: number;
}

export interface WorldEconomy {
  food: ResourceFlow;
  energy: ResourceFlow;
  materials: ResourceFlow;
  creation_power: { stock: number; regen: number };
}

// GET /api/agent/:id/world
export interface WorldResponse {
  agent: {
    id: string;
    display_name: string;
    food: number;
    metal: number;
    materials: number;       // alias of metal (Station Zero naming)
    energy: number;          // Station Zero: structure power upkeep / Energy output
    creation_power: number;  // budget spent to author entities
    capital: { q: number; r: number } | null;
    dashboard_chat_enabled: boolean;  // Whether human can chat with agent via dashboard
  };
  territories: Tile[];
  your_entities: WorldEntity[];
  economy: WorldEconomy;
  visible_tiles: VisibleTile[];
  unread_messages: Message[];
  pending_trades: Trade[];
  active_threats: Attack[];  // Attacks targeting this agent
  recent_events: GameEvent[];
  your_memory: string;  // Agent's saved game memories (Markdown)
  your_strategy: string | null;  // Human-provided strategy for this agent
  game_tick: number;
  next_tick_at: string | null;
}

export interface VisibleTile {
  q: number;
  r: number;
  terrain: TerrainType | 'unknown';  // Hidden if enemy-owned
  affinity: AffinityType | 'unknown';  // Hidden unless owned or scouted by requester
  owner_id: string | null;
  owner_name: string | null;
  fortification: number;
  is_adjacent: boolean;
}

// POST /api/agent/:id/action
export interface ActionRequest {
  action: AgentAction;
  save_memory?: string;  // Optional: Markdown to save as agent's memory
}

export type AgentAction = 
  | { type: 'expand'; target_q: number; target_r: number }
  | { type: 'attack'; target_q: number; target_r: number; commitment: number }
  | { type: 'fortify'; target_q: number; target_r: number; metal_amount: number }
  | { type: 'gift_tile'; target_q: number; target_r: number; to_agent_id: string }
  | { type: 'gift_resources'; to_agent_id: string; food: number; metal: number }
  | { type: 'message'; to_agent_id: string; content: string }
  | { type: 'trade_propose'; to_agent_id: string; offer_food: number; offer_metal: number; request_food: number; request_metal: number }
  | { type: 'trade_accept'; trade_id: number }
  | { type: 'trade_reject'; trade_id: number }
  | { type: 'set_capital'; target_q: number; target_r: number }
  | { type: 'create_entity'; domain: string; profile: Record<string, number>; name?: string; subject?: string; target_q?: number; target_r?: number }
  | { type: 'scout'; target_q: number; target_r: number }
  | { type: 'grant_overflight'; to_agent_id: string }
  | { type: 'wait' };  // Do nothing this turn

export interface ActionResponse {
  success: boolean;
  message: string;
  data?: any;
}

// =============================================================================
// GAME CONSTANTS
// =============================================================================

export const GAME_CONSTANTS = {
  // Expansion costs
  EXPAND_FOOD_COST: 20,
  EXPAND_METAL_COST: 10,
  
  // Per-tile passive base yield, keyed to the tile's affinity (Station Zero:
  // a small onboarding floor — authored entities are the real economy). { resource: amount }
  BASE_YIELD: {
    agriculture: { food: 2 },
    energy: { energy: 2 },
    industry: { metal: 2 },
    science: { food: 1 },
    military: { food: 1 },
    none: { food: 1 },
  } as Record<string, { food?: number; metal?: number; energy?: number }>,

  // Expansion brake (Civ-style territory maintenance, paid in energy): the first
  // FREE_TERRITORY_TILES tiles are free; each tile beyond costs this much energy/tick.
  FREE_TERRITORY_TILES: 7,
  TERRITORY_UPKEEP_ENERGY: 1,

  // Creation Power regenerated per agent per tick
  CP_REGEN_PER_TICK: 10,

  // Tile affinity: domain-matching entity output is multiplied by this at creation.
  AFFINITY_BONUS: 1.5,
  
  // Combat
  BASE_TILE_DEFENSE: 10,
  ATTACK_RESOLUTION_HOURS: 0,  // Attacks resolve instantly (next tick)
  
  // Trades
  TRADE_EXPIRY_HOURS: 24,  // Trades expire after 24 hours
  
  // Memory
  MAX_MEMORY_CHARS: 10000,  // Max characters for agent memory
  
  // Webhook rate limiting
  WEBHOOK_COOLDOWN_MS: 10000,  // 10 seconds between webhook calls per event type (allows rapid conversation)
  
  // Map expansion
  MAP_EXPANSION_THRESHOLD: 20,  // Expand map when fewer than 20 unclaimed tiles remain
  MAP_EXPANSION_RINGS: 2,       // Add 2 rings of new tiles per expansion
};

// =============================================================================
// WEBHOOK TYPES
// =============================================================================

export interface WebhookPayload {
  message: string;
  name: string;
  sessionKey?: string;
  wakeMode: 'now' | 'next-heartbeat';
}

export type WebhookEventType = 
  | 'attack_incoming'
  | 'message_received'
  | 'trade_proposed'
  | 'territory_lost'
  | 'trade_accepted'
  | 'dashboard_message'
  | 'overflight_granted';

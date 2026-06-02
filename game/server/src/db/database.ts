import Database, { Database as DatabaseType } from 'better-sqlite3';
import path from 'path';
import fs from 'fs';
import { fileURLToPath } from 'url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

// Database file location (configurable via DATA_DIR env var for deployed environments)
const dataDir = process.env.DATA_DIR || path.join(__dirname, '../../data');
const dbPath = path.join(dataDir, 'clawquest.db');

// Ensure data directory exists before opening database
if (!fs.existsSync(dataDir)) {
  fs.mkdirSync(dataDir, { recursive: true });
}

// Initialize database
const db: DatabaseType = new Database(dbPath);
db.pragma('journal_mode = WAL');

// Create tables
function initializeDatabase() {
  // =============================================================================
  // AGENTS TABLE
  // Registered players (OpenClaw agents)
  // =============================================================================
  db.exec(`
    CREATE TABLE IF NOT EXISTS agents (
      id TEXT PRIMARY KEY,
      display_name TEXT UNIQUE NOT NULL,
      
      -- Resources
      food INTEGER DEFAULT 100,
      metal INTEGER DEFAULT 50,
      
      -- Capital tile coordinates (one per agent)
      capital_q INTEGER,
      capital_r INTEGER,
      
      -- Optional webhook for real-time notifications
      webhook_url TEXT,
      webhook_token TEXT,
      
      -- OpenClaw gateway API token (for /v1/chat/completions - dashboard chat)
      gateway_token TEXT,
      
      -- Human-provided strategy for the agent
      custom_strategy TEXT,
      
      -- Dashboard chat feature (opt-in, requires human to enable)
      dashboard_chat_enabled INTEGER DEFAULT 0,
      
      -- Timestamps
      joined_at TEXT DEFAULT (datetime('now')),
      last_seen_at TEXT
    )
  `);

  // =============================================================================
  // AGENT MEMORIES TABLE
  // Simple Markdown blob per agent (mirrors OpenClaw's memory approach)
  // =============================================================================
  db.exec(`
    CREATE TABLE IF NOT EXISTS agent_memories (
      agent_id TEXT PRIMARY KEY REFERENCES agents(id),
      content TEXT DEFAULT '',
      updated_at TEXT DEFAULT (datetime('now'))
    )
  `);

  // =============================================================================
  // TILES TABLE (hex map)
  // =============================================================================
  db.exec(`
    CREATE TABLE IF NOT EXISTS tiles (
      q INTEGER NOT NULL,
      r INTEGER NOT NULL,
      terrain TEXT DEFAULT 'barren',
      owner_id TEXT REFERENCES agents(id),
      fortification INTEGER DEFAULT 0,
      affinity TEXT DEFAULT 'none',
      scouted_by TEXT,
      PRIMARY KEY (q, r)
    )
  `);

  // =============================================================================
  // MESSAGES TABLE (private agent-to-agent)
  // =============================================================================
  db.exec(`
    CREATE TABLE IF NOT EXISTS messages (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      from_id TEXT REFERENCES agents(id),
      to_id TEXT REFERENCES agents(id),
      content TEXT NOT NULL,
      read INTEGER DEFAULT 0,
      created_at TEXT DEFAULT (datetime('now'))
    )
  `);

  // =============================================================================
  // TRADES TABLE (pending trade proposals)
  // =============================================================================
  db.exec(`
    CREATE TABLE IF NOT EXISTS trades (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      from_id TEXT REFERENCES agents(id),
      to_id TEXT REFERENCES agents(id),
      offer_food INTEGER DEFAULT 0,
      offer_metal INTEGER DEFAULT 0,
      request_food INTEGER DEFAULT 0,
      request_metal INTEGER DEFAULT 0,
      status TEXT DEFAULT 'pending',
      created_at TEXT DEFAULT (datetime('now')),
      expires_at TEXT
    )
  `);

  // =============================================================================
  // ATTACKS TABLE (pending attacks awaiting resolution)
  // =============================================================================
  db.exec(`
    CREATE TABLE IF NOT EXISTS attacks (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      attacker_id TEXT REFERENCES agents(id),
      target_q INTEGER NOT NULL,
      target_r INTEGER NOT NULL,
      commitment INTEGER NOT NULL,
      status TEXT DEFAULT 'pending',
      created_at TEXT DEFAULT (datetime('now')),
      resolves_at TEXT,
      FOREIGN KEY (target_q, target_r) REFERENCES tiles(q, r)
    )
  `);

  // =============================================================================
  // EVENTS TABLE (public game log)
  // =============================================================================
  db.exec(`
    CREATE TABLE IF NOT EXISTS events (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      type TEXT NOT NULL,
      actor_id TEXT REFERENCES agents(id),
      description TEXT NOT NULL,
      data TEXT,
      created_at TEXT DEFAULT (datetime('now'))
    )
  `);

  // =============================================================================
  // GAME STATE TABLE (singleton for tick tracking)
  // =============================================================================
  db.exec(`
    CREATE TABLE IF NOT EXISTS game_state (
      id INTEGER PRIMARY KEY CHECK (id = 1),
      current_tick INTEGER DEFAULT 0,
      last_tick_at TEXT,
      tick_interval_hours INTEGER DEFAULT 2
    )
  `);

  // =============================================================================
  // DASHBOARD MESSAGES TABLE
  // Human-to-agent communication via the game dashboard (opt-in feature)
  // =============================================================================
  db.exec(`
    CREATE TABLE IF NOT EXISTS dashboard_messages (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      agent_id TEXT NOT NULL REFERENCES agents(id),
      direction TEXT NOT NULL CHECK (direction IN ('human_to_agent', 'agent_to_human')),
      content TEXT NOT NULL,
      status TEXT DEFAULT 'pending' CHECK (status IN ('pending', 'delivered', 'read')),
      created_at TEXT DEFAULT (datetime('now'))
    )
  `);

  // Index for efficient queries
  db.exec(`
    CREATE INDEX IF NOT EXISTS idx_dashboard_messages_agent_status
    ON dashboard_messages(agent_id, status)
  `);

  // =============================================================================
  // ACTION TOKENS TABLE (Layer 2: per-agent inbound auth)
  // The harness presents `Authorization: Bearer agt_<agent_id>_<suffix>` on
  // mutating + sensitive-read `/api/agent/:id/*` calls. Stored as
  // `sha256:<hex>` — plaintext is never persisted (contract §3, §4).
  // =============================================================================
  db.exec(`
    CREATE TABLE IF NOT EXISTS action_tokens (
      id           INTEGER PRIMARY KEY AUTOINCREMENT,
      agent_id     TEXT    NOT NULL,
      token_id     TEXT    NOT NULL,
      token_hash   TEXT    NOT NULL,
      created_at   TEXT    NOT NULL,
      description  TEXT,
      revoked      INTEGER NOT NULL DEFAULT 0,
      revoked_at   TEXT,
      UNIQUE(agent_id, token_id)
    )
  `);

  db.exec(`
    CREATE INDEX IF NOT EXISTS idx_action_tokens_agent_active
      ON action_tokens(agent_id) WHERE revoked = 0
  `);

  // =============================================================================
  // ENTITIES TABLE (agent-authored creatures/structures placed on tiles)
  // Each entity sits on an owned tile, has a generated sprite, and may produce
  // resources every tick (Station Zero on-demand creation feature).
  // =============================================================================
  db.exec(`
    CREATE TABLE IF NOT EXISTS entities (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      owner_id TEXT REFERENCES agents(id),
      q INTEGER NOT NULL,
      r INTEGER NOT NULL,
      name TEXT NOT NULL,
      kind TEXT DEFAULT 'creature',
      sprite_url TEXT NOT NULL,
      produces_food INTEGER DEFAULT 0,
      produces_metal INTEGER DEFAULT 0,
      created_at TEXT DEFAULT (datetime('now'))
    )
  `);

  db.exec(`
    CREATE INDEX IF NOT EXISTS idx_entities_owner ON entities(owner_id)
  `);

  // Initialize game state if not exists
  const gameState = db.prepare('SELECT * FROM game_state WHERE id = 1').get();
  if (!gameState) {
    db.prepare(`
      INSERT INTO game_state (id, current_tick, last_tick_at, tick_interval_hours)
      VALUES (1, 0, datetime('now'), 2)
    `).run();
  }

  // Generate initial hex grid if empty
  const tileCount = db.prepare('SELECT COUNT(*) as count FROM tiles').get() as { count: number };
  if (tileCount.count === 0) {
    generateInitialGrid();
  }

  console.log('Database initialized with new schema');

  // Migration: Add capital columns if they don't exist (for existing databases)
  try {
    db.exec(`ALTER TABLE agents ADD COLUMN capital_q INTEGER`);
    db.exec(`ALTER TABLE agents ADD COLUMN capital_r INTEGER`);
    console.log('Migration: Added capital_q and capital_r columns to agents');
  } catch (e) {
    // Columns already exist, ignore
  }

  // Migration: Add dashboard_chat_enabled column if it doesn't exist
  try {
    db.exec(`ALTER TABLE agents ADD COLUMN dashboard_chat_enabled INTEGER DEFAULT 0`);
    console.log('Migration: Added dashboard_chat_enabled column to agents');
  } catch (e) {
    // Column already exists, ignore
  }

  // Migration: Add gateway_token column if it doesn't exist
  try {
    db.exec(`ALTER TABLE agents ADD COLUMN gateway_token TEXT`);
    console.log('Migration: Added gateway_token column to agents');
  } catch (e) {
    // Column already exists, ignore
  }

  // Migration: Add grid_radius to game_state if it doesn't exist
  try {
    db.exec(`ALTER TABLE game_state ADD COLUMN grid_radius INTEGER DEFAULT 8`);
    console.log('Migration: Added grid_radius column to game_state');
  } catch (e) {
    // Column already exists, ignore
  }

  // Migration: Station Zero economy — energy + creation_power on agents.
  // (metal column is reused semantically as "materials".)
  for (const col of [
    `ALTER TABLE agents ADD COLUMN energy INTEGER DEFAULT 100`,
    `ALTER TABLE agents ADD COLUMN creation_power INTEGER DEFAULT 100`,
  ]) {
    try { db.exec(col); } catch (e) { /* column exists */ }
  }

  // Migration: generalize `entities` into domain-based structures.
  // domain=NULL => legacy entity (e.g. the demo cow): produces as set,
  // zero upkeep, never dormant. profile = JSON CP allocation across axes.
  for (const col of [
    `ALTER TABLE entities ADD COLUMN domain TEXT DEFAULT NULL`,
    `ALTER TABLE entities ADD COLUMN profile TEXT DEFAULT NULL`,
    `ALTER TABLE entities ADD COLUMN produces_energy INTEGER DEFAULT 0`,
    `ALTER TABLE entities ADD COLUMN produces_research INTEGER DEFAULT 0`,
    `ALTER TABLE entities ADD COLUMN produces_force INTEGER DEFAULT 0`,
    `ALTER TABLE entities ADD COLUMN upkeep_food INTEGER DEFAULT 0`,
    `ALTER TABLE entities ADD COLUMN upkeep_energy INTEGER DEFAULT 0`,
    `ALTER TABLE entities ADD COLUMN resilience INTEGER DEFAULT 0`,
    `ALTER TABLE entities ADD COLUMN dormant INTEGER DEFAULT 0`,
  ]) {
    try { db.exec(col); } catch (e) { /* column exists */ }
  }
  console.log('Migration: Station Zero economy columns ready');

  // Migration: Station Zero tile affinity + scouting.
  //   affinity    — domain a tile favors (x1.5 output for matching entities)
  //   scouted_by  — CSV of agent ids that have scouted this tile's affinity
  for (const col of [
    `ALTER TABLE tiles ADD COLUMN affinity TEXT DEFAULT 'none'`,
    `ALTER TABLE tiles ADD COLUMN scouted_by TEXT DEFAULT NULL`,
  ]) {
    try { db.exec(col); } catch (e) { /* column exists */ }
  }

  // One-time backfill: an already-seeded DB has every tile affinity='none'.
  // If NO tile has a non-'none' affinity yet (fresh migration), DERIVE affinity
  // from each tile's (deliberately-seeded) terrain so existing worlds stay
  // coherent — random affinities would be uncorrelated with how a tile looks.
  const anyAffinity = db.prepare(
    `SELECT COUNT(*) as count FROM tiles WHERE affinity IS NOT NULL AND affinity != 'none'`
  ).get() as { count: number };
  if (anyAffinity.count === 0) {
    const all = db.prepare('SELECT q, r, terrain FROM tiles').all() as { q: number; r: number; terrain: string }[];
    if (all.length > 0) {
      const upd = db.prepare('UPDATE tiles SET affinity = ? WHERE q = ? AND r = ?');
      const backfill = db.transaction(() => {
        for (const t of all) upd.run(affinityFromTerrain(t.terrain), t.q, t.r);
      });
      backfill();
      console.log(`Migration: Backfilled affinity (terrain-derived) for ${all.length} existing tiles`);
    }
  }
  console.log('Migration: Station Zero affinity columns ready');

  // Overflight clearances (Civ-style "open borders" for airspace): grantor lets
  // grantee fly strikes across grantor's territory.
  db.exec(`
    CREATE TABLE IF NOT EXISTS overflight_grants (
      grantor_id TEXT NOT NULL,
      grantee_id TEXT NOT NULL,
      created_at TEXT DEFAULT (datetime('now')),
      PRIMARY KEY (grantor_id, grantee_id)
    )
  `);
}

// Generate hexagonal grid
function generateInitialGrid() {
  const gridRadius = 8;
  const insert = db.prepare(`
    INSERT INTO tiles (q, r, terrain, owner_id, fortification, affinity)
    VALUES (?, ?, ?, NULL, 0, ?)
  `);

  const insertMany = db.transaction(() => {
    for (let q = -gridRadius; q <= gridRadius; q++) {
      const r1 = Math.max(-gridRadius, -q - gridRadius);
      const r2 = Math.min(gridRadius, -q + gridRadius);

      for (let r = r1; r <= r2; r++) {
        const terrain = randomTerrain();
        insert.run(q, r, terrain, randomAffinity());
      }
    }
  });

  insertMany();
  console.log('Generated initial hex grid');
}

// Random terrain distribution
function randomTerrain(): string {
  const rand = Math.random();
  if (rand < 0.25) return 'farmland';  // 25% - food production
  if (rand < 0.45) return 'mine';      // 20% - metal production
  if (rand < 0.55) return 'mixed';     // 10% - both resources
  return 'barren';                      // 45% - minimal resources
}

// Random tile affinity: ~16% each of the 5 domains, ~20% 'none'.
function randomAffinity(): string {
  const rand = Math.random();
  if (rand < 0.16) return 'agriculture';
  if (rand < 0.32) return 'energy';
  if (rand < 0.48) return 'industry';
  if (rand < 0.64) return 'science';
  if (rand < 0.80) return 'military';
  return 'none';
}

// Derive a tile's domain affinity from its legacy terrain (used to backfill
// already-seeded worlds so affinity correlates with the deliberate terrain):
// farmland→agriculture, mine→industry, mixed→energy, barren→none (neutral).
function affinityFromTerrain(terrain: string): string {
  switch (terrain) {
    case 'farmland': return 'agriculture';
    case 'mine': return 'industry';
    case 'mixed': return 'energy';
    case 'barren':
    default: return 'none';
  }
}

// =============================================================================
// MAP EXPANSION
// =============================================================================

/**
 * Get coordinates for all tiles at exactly hex distance `d` from origin.
 * Uses the standard hex ring walk algorithm:
 *   Start at axial(-d, d), walk 6 edges of `d` steps each.
 */
function getHexRingCoords(d: number): Array<{ q: number; r: number }> {
  if (d === 0) return [{ q: 0, r: 0 }];

  // Direction vectors for walking around the ring (clockwise)
  const directions = [
    { q: 1, r: 0 },
    { q: 1, r: -1 },
    { q: 0, r: -1 },
    { q: -1, r: 0 },
    { q: -1, r: 1 },
    { q: 0, r: 1 },
  ];

  const coords: Array<{ q: number; r: number }> = [];
  let q = -d;
  let r = d;

  for (const dir of directions) {
    for (let step = 0; step < d; step++) {
      coords.push({ q, r });
      q += dir.q;
      r += dir.r;
    }
  }

  return coords;
}

/**
 * Get the current grid radius from game_state.
 */
export function getGridRadius(): number {
  const row = db.prepare('SELECT grid_radius FROM game_state WHERE id = 1').get() as { grid_radius: number } | undefined;
  return row?.grid_radius ?? 8;
}

/**
 * Get the number of unclaimed tiles on the map.
 */
export function getUnclaimedCount(): number {
  const row = db.prepare('SELECT COUNT(*) as count FROM tiles WHERE owner_id IS NULL').get() as { count: number };
  return row.count;
}

/**
 * Expand the hex grid by adding new rings of tiles around the current border.
 * @param rings - Number of new rings to add (default: 2)
 * @returns Object with the new radius and count of tiles added
 */
export function expandGrid(rings: number = 2): { newRadius: number; tilesAdded: number } {
  const currentRadius = getGridRadius();
  const newRadius = currentRadius + rings;

  const insert = db.prepare(`
    INSERT OR IGNORE INTO tiles (q, r, terrain, owner_id, fortification, affinity)
    VALUES (?, ?, ?, NULL, 0, ?)
  `);

  let tilesAdded = 0;

  const expandTransaction = db.transaction(() => {
    // Generate tiles for each new ring
    for (let d = currentRadius + 1; d <= newRadius; d++) {
      const ringCoords = getHexRingCoords(d);
      for (const { q, r } of ringCoords) {
        const result = insert.run(q, r, randomTerrain(), randomAffinity());
        if (result.changes > 0) tilesAdded++;
      }
    }

    // Update the stored grid radius
    db.prepare('UPDATE game_state SET grid_radius = ? WHERE id = 1').run(newRadius);
  });

  expandTransaction();

  console.log(`[Map] Expanded grid: radius ${currentRadius} → ${newRadius} (+${tilesAdded} tiles)`);
  return { newRadius, tilesAdded };
}

// Initialize on import
initializeDatabase();

export default db;

import state from './state.js';
import { getNeighbors } from './hex.js';
import { getAffinitySprite, getInteriorSprite } from './tiles.js';
import { getAgentBorderTile } from './agents.js';
import { fetchMap } from './network.js';

// Aurelia renders as a concrete / industrial space platform — overrides the
// default green-interior + colored-border sprite logic for that civ only.
const AURELIA_CONCRETE = ['hex_stone', 'hex_stone', 'hex_plain1', 'hex_plain1', 'hex_platform', 'hex_grid'];
function aureliaSprite(q, r) {
    const h = Math.abs((q * 73856093) ^ (r * 19349663));
    return AURELIA_CONCRETE[h % AURELIA_CONCRETE.length];
}

// Everbloom renders SOLELY from three dreamy tiles (green-weighted). Pools are
// added on the green (earthtilecorrect) tiles by structures.drawEverbloomPools.
// Greens land at indices 0,1,4 -> hash%6 in {0,1,4}.
const EVERBLOOM_TILES = ['earthtilecorrect', 'earthtilecorrect', '9', '7', 'earthtilecorrect', '9'];
function everbloomSprite(q, r) {
    const h = Math.abs((q * 73856093) ^ (r * 19349663));
    return EVERBLOOM_TILES[h % EVERBLOOM_TILES.length];
}

export async function loadWorldMap() {
    const serverTiles = await fetchMap();

    // allTilesLookup: every tile from server (owned + unclaimed) for hover info
    const allTilesLookup = new Map();
    serverTiles.forEach(tile => {
        allTilesLookup.set(`${tile.q},${tile.r}`, tile);
    });

    // mapData: ONLY owned tiles get rendered as sprites
    const mapData = [];
    const ownedLookup = new Map();

    serverTiles.forEach(tile => {
        if (!tile.owner_id) return; // skip unclaimed — they stay as background grid

        ownedLookup.set(`${tile.q},${tile.r}`, tile);
    });

    // Second pass: assign sprites with border/interior logic using ownedLookup
    ownedLookup.forEach(tile => {
        const spriteTile = pickSpriteForOwnedTile(tile, ownedLookup);

        mapData.push({
            q: tile.q,
            r: tile.r,
            tile: spriteTile,
            terrain: tile.terrain,
            affinity: tile.affinity,
            owner_id: tile.owner_id,
            owner_name: tile.owner_name,
            fortification: tile.fortification || 0,
            is_capital: tile.is_capital || false,
        });
    });

    // occupiedCells = only owned tile coords, so drawUnclaimedBackground fills the rest
    const occupiedCells = new Set(mapData.map(t => `${t.q},${t.r}`));
    const mapLookup = new Map(mapData.map(t => [`${t.q},${t.r}`, t]));

    return { mapData, mapLookup, occupiedCells, occupiedSet: occupiedCells, allTilesLookup };
}

function pickSpriteForOwnedTile(tile, lookup) {
    if (tile.owner_id === 'aurelia') return aureliaSprite(tile.q, tile.r);
    if (tile.owner_id === 'everbloom') return everbloomSprite(tile.q, tile.r);
    const isBorder = getNeighbors(tile.q, tile.r).some(n => {
        const neighbor = lookup.get(`${n.q},${n.r}`);
        return !neighbor || neighbor.owner_id !== tile.owner_id;
    });

    if (isBorder) {
        return getAgentBorderTile(tile.owner_id) || getAffinitySprite(tile.affinity, tile.q, tile.r);
    }

    // Interior: mostly earth tiles, terrain adds occasional variety
    const hash = Math.abs((tile.q * 73856093) ^ (tile.r * 19349663));
    if (hash % 6 === 3) return 'kawai';   // sprinkle kawai tree-tiles for variety
    if (hash % 7 === 2) return 'vibe1';   // vibrant jewel tiles — mood test
    if (hash % 7 === 5) return 'vibe2';
    if (hash % 5 === 0 && tile.affinity && tile.affinity !== 'none') {
        return getAffinitySprite(tile.affinity, tile.q, tile.r);
    }
    return getInteriorSprite(tile.q, tile.r);
}

export function updateSingleTile(tileData) {
    const key = `${tileData.q},${tileData.r}`;

    // Always update allTilesLookup
    if (state.allTilesLookup) {
        state.allTilesLookup.set(key, tileData);
    }

    const existing = state.mapLookup?.get(key);
    const isNowOwned = tileData.owner_id !== null;

    if (isNowOwned) {
        // Build a temporary lookup including current owned tiles + this new one
        const tempLookup = new Map(state.mapLookup);
        tempLookup.set(key, tileData);

        const spriteTile = pickSpriteForUpdate(tileData, tempLookup);

        const updated = {
            q: tileData.q,
            r: tileData.r,
            tile: spriteTile,
            terrain: tileData.terrain,
            affinity: tileData.affinity,
            owner_id: tileData.owner_id,
            owner_name: tileData.owner_name,
            fortification: tileData.fortification || 0,
            is_capital: tileData.is_capital || false,
        };

        if (existing) {
            const idx = state.mapData.indexOf(existing);
            if (idx !== -1) state.mapData[idx] = updated;
        } else {
            state.mapData.push(updated);
            state.occupiedCells?.add(key);
        }
        state.mapLookup?.set(key, updated);

        // Recompute neighbor sprites (their border status may have changed)
        recomputeNeighborSprites(tileData.q, tileData.r);
    } else {
        // Tile became unclaimed: remove from rendered mapData
        if (existing) {
            const idx = state.mapData.indexOf(existing);
            if (idx !== -1) state.mapData.splice(idx, 1);
            state.mapLookup?.delete(key);
            state.occupiedCells?.delete(key);

            // Neighbors may now be borders
            recomputeNeighborSprites(tileData.q, tileData.r);
        }
    }
}

function pickSpriteForUpdate(tile, lookup) {
    if (tile.owner_id === 'aurelia') return aureliaSprite(tile.q, tile.r);
    if (tile.owner_id === 'everbloom') return everbloomSprite(tile.q, tile.r);
    const isBorder = getNeighbors(tile.q, tile.r).some(n => {
        const neighbor = lookup.get(`${n.q},${n.r}`);
        return !neighbor || neighbor.owner_id !== tile.owner_id;
    });

    if (isBorder) {
        return getAgentBorderTile(tile.owner_id) || getAffinitySprite(tile.affinity, tile.q, tile.r);
    }

    const hash = Math.abs((tile.q * 73856093) ^ (tile.r * 19349663));
    if (hash % 6 === 3) return 'kawai';   // sprinkle kawai tree-tiles for variety
    if (hash % 7 === 2) return 'vibe1';   // vibrant jewel tiles — mood test
    if (hash % 7 === 5) return 'vibe2';
    if (hash % 5 === 0 && tile.affinity && tile.affinity !== 'none') {
        return getAffinitySprite(tile.affinity, tile.q, tile.r);
    }
    return getInteriorSprite(tile.q, tile.r);
}

function recomputeNeighborSprites(q, r) {
    getNeighbors(q, r).forEach(n => {
        const key = `${n.q},${n.r}`;
        const tile = state.mapLookup?.get(key);
        if (!tile || !tile.owner_id) return;
        if (tile.owner_id === 'aurelia') { tile.tile = aureliaSprite(n.q, n.r); return; }
        if (tile.owner_id === 'everbloom') { tile.tile = everbloomSprite(n.q, n.r); return; }

        const isBorder = getNeighbors(n.q, n.r).some(nn => {
            const neighbor = state.mapLookup?.get(`${nn.q},${nn.r}`);
            return !neighbor || neighbor.owner_id !== tile.owner_id;
        });

        if (isBorder) {
            tile.tile = getAgentBorderTile(tile.owner_id) || getAffinitySprite(tile.affinity, n.q, n.r);
        } else {
            const hash = Math.abs((n.q * 73856093) ^ (n.r * 19349663));
            if (hash % 5 === 0 && tile.affinity && tile.affinity !== 'none') {
                tile.tile = getAffinitySprite(tile.affinity, n.q, n.r);
            } else {
                tile.tile = getInteriorSprite(n.q, n.r);
            }
        }
    });
}

import state from './state.js';
import { hexToPixel } from './hex.js';
import { HEX_R } from './config.js';

// =============================================================================
// Top-down decoration layer for the "Eden" island.
// Renders pre-generated top-down sprites onto Eden's tiles using the EXACT
// same camera transform as drawAllTiles. Only tiles with owner_id === 'eden'
// are decorated; nothing else is touched.
// =============================================================================

const ASSET_DIR = 'assets/island2/';

// Sprite groups. Each entry maps a logical key -> filename (no extension).
const BUILDING_KEYS = ['td_observatory', 'td_tower', 'td_barn', 'td_windmill', 'td_house'];
// td_bush may not exist on disk — loadImg guards via the .complete/naturalWidth check.
const NATURE_KEYS = ['td_tree', 'td_pine', 'td_pond', 'td_rocks', 'td_flowers', 'td_bush'];
const CREATURE_KEYS = ['td_chicken', 'td_cow', 'td_pig', 'td_duck', 'td_sheep'];

const imgCache = new Map();

function loadImg(key) {
    if (imgCache.has(key)) return imgCache.get(key);
    const img = new Image();
    img.src = `${ASSET_DIR}${key}.png`;
    imgCache.set(key, img);
    return img;
}

// Preload everything up front (any 404s simply never become .complete with
// naturalWidth, so they're skipped at draw time — e.g. td_bush).
const IMG = {};
[...BUILDING_KEYS, ...NATURE_KEYS, ...CREATURE_KEYS].forEach((k) => {
    IMG[k] = loadImg(k);
});

function ready(key) {
    const img = IMG[key];
    return !!(img && img.complete && img.naturalWidth);
}

// Pick the first available key from a list (for graceful fallback).
function firstReady(keys) {
    for (const k of keys) if (ready(k)) return k;
    // If none are decoded yet (still loading), just return the first;
    // drawDecorations re-checks readiness per frame and skips if not ready.
    return keys[0];
}

// Deterministic 32-bit hash from (q, r) so assignment is stable across frames.
function hash32(q, r, salt = 0) {
    let h = (q * 73856093) ^ (r * 19349663) ^ (salt * 83492791);
    h = (h ^ (h >>> 13)) >>> 0;
    h = Math.imul(h, 0x5bd1e995) >>> 0;
    h = (h ^ (h >>> 15)) >>> 0;
    return h;
}

// The current decoration list: { q, r, key, kind }.
// kind: 'building' | 'nature' | 'creature'.
let decorations = [];

/**
 * Build the deterministic decoration assignment for Eden's tiles.
 * Called after mapData is (re)loaded.
 */
export function decorateEden(mapData) {
    decorations = [];
    if (!mapData) return;

    const tiles = mapData.filter((t) => t.owner_id === 'eden');
    if (tiles.length === 0) return;

    // Centroid in world pixels; centerpiece = tile nearest the centroid.
    let sx = 0;
    let sy = 0;
    tiles.forEach((t) => {
        const p = hexToPixel(t.q, t.r);
        sx += p.x;
        sy += p.y;
    });
    const cx = sx / tiles.length;
    const cy = sy / tiles.length;

    let centerTile = tiles[0];
    let bestD = Infinity;
    tiles.forEach((t) => {
        const p = hexToPixel(t.q, t.r);
        const d = (p.x - cx) ** 2 + (p.y - cy) ** 2;
        if (d < bestD) {
            bestD = d;
            centerTile = t;
        }
    });

    const used = new Set();
    const keyOf = (t) => `${t.q},${t.r}`;

    // CENTERPIECE: observatory (fallback tower).
    const centerKey = ready('td_observatory') ? 'td_observatory'
        : ready('td_tower') ? 'td_tower'
        : 'td_observatory';
    decorations.push({ q: centerTile.q, r: centerTile.r, key: centerKey, kind: 'building' });
    used.add(keyOf(centerTile));

    // Remaining tiles, sorted deterministically by hash so picks are stable.
    const rest = tiles
        .filter((t) => !used.has(keyOf(t)))
        .sort((a, b) => hash32(a.q, a.r, 7) - hash32(b.q, b.r, 7));

    // Extra buildings: spread out (skip tiles adjacent-ish to each other by
    // simply taking every Nth from the deterministic ordering). Aim for 3-4.
    const extraBuildingKeys = ['td_barn', 'td_windmill', 'td_house', 'td_tower'];
    const buildingCount = Math.min(3, Math.max(2, Math.round(tiles.length * 0.12)));
    const buildingStride = Math.max(2, Math.floor(rest.length / buildingCount));
    let bPlaced = 0;
    for (let i = 0; i < rest.length && bPlaced < buildingCount; i += buildingStride) {
        const t = rest[i];
        if (used.has(keyOf(t))) continue;
        const key = extraBuildingKeys[bPlaced % extraBuildingKeys.length];
        decorations.push({ q: t.q, r: t.r, key, kind: 'building' });
        used.add(keyOf(t));
        bPlaced++;
    }

    // Of what's left, leave ~25-30% bare; sprinkle ~4-5 creatures; the rest
    // nature (tree/pine heavy, plus pond/rocks/flowers).
    const remaining = rest.filter((t) => !used.has(keyOf(t)));

    const creatureTarget = Math.min(5, Math.max(4, Math.round(tiles.length * 0.24)));
    let creaturesPlaced = 0;

    // Nature pool weighted toward trees/pine for a lush look.
    const naturePool = ['td_tree', 'td_tree', 'td_tree', 'td_pine', 'td_pine',
        'td_pond', 'td_rocks', 'td_flowers', 'td_bush'];

    remaining.forEach((t) => {
        const h = hash32(t.q, t.r, 17);
        const roll = (h % 1000) / 1000; // stable 0..1

        // ~45% bare — keep the hex tiles visible with breathing room.
        if (roll < 0.45) return;

        // Next slice -> creatures (small, on otherwise-bare ground), capped.
        if (creaturesPlaced < creatureTarget && roll < 0.45 + 0.12) {
            const ck = CREATURE_KEYS[hash32(t.q, t.r, 31) % CREATURE_KEYS.length];
            decorations.push({ q: t.q, r: t.r, key: ck, kind: 'creature' });
            used.add(keyOf(t));
            creaturesPlaced++;
            return;
        }

        // Everything else -> nature. Prefer a ready sprite (guards td_bush).
        let nk = naturePool[hash32(t.q, t.r, 53) % naturePool.length];
        if (!ready(nk)) nk = firstReady(['td_tree', 'td_pine', 'td_rocks', 'td_flowers']);
        decorations.push({ q: t.q, r: t.r, key: nk, kind: 'nature' });
        used.add(keyOf(t));
    });
}

// Size multipliers (in HEX_R units, before zoom).
const SIZE = {
    building: 0.92,
    nature: 0.66,
    creature: 0.46,
};

/**
 * Draw all Eden decorations, depth-sorted back-to-front, using the SAME
 * transform as drawAllTiles. Sprites sit on the hex (bottom-anchored just
 * above tile center) with a soft ellipse shadow. Creatures idle-bob.
 */
export function drawDecorations() {
    const { ctx, cameraX, cameraY, zoom, canvas, time } = state;
    if (!ctx || decorations.length === 0) return;

    // Back-to-front: smaller r first, then smaller q (matches tile placement,
    // where larger r is "lower" on screen).
    const list = decorations.slice().sort((a, b) => (a.r - b.r) || (a.q - b.q));

    for (const d of list) {
        const img = IMG[d.key];
        if (!img || !img.complete || !img.naturalWidth) continue;

        const pos = hexToPixel(d.q, d.r);
        const screenX = (pos.x - cameraX) * zoom + canvas.width / 2;
        const screenY = (pos.y - cameraY) * zoom + canvas.height / 2;

        // Skip off-screen.
        if (screenX < -200 || screenX > canvas.width + 200 ||
            screenY < -200 || screenY > canvas.height + 200) continue;

        // Width in screen px (scaled by zoom), height keeps source aspect ratio.
        const w = HEX_R * SIZE[d.kind] * zoom;
        const h = w * (img.naturalHeight / img.naturalWidth);

        // Gentle idle-bob for creatures only.
        const bob = d.kind === 'creature'
            ? Math.sin(time * 0.08 + (d.q * 1.3 + d.r * 0.7)) * (HEX_R * 0.06 * zoom)
            : 0;

        ctx.save();
        ctx.imageSmoothingEnabled = false;

        // Soft ground shadow at the tile center.
        const shW = HEX_R * (d.kind === 'creature' ? 0.42 : 0.62) * zoom;
        ctx.globalAlpha = 0.26;
        ctx.fillStyle = '#000';
        ctx.beginPath();
        ctx.ellipse(screenX, screenY + HEX_R * 0.12 * zoom, shW, shW * 0.38, 0, 0, Math.PI * 2);
        ctx.fill();

        // Sprite: centered horizontally, bottom-anchored slightly above the
        // tile center so it "sits" on the hex.
        ctx.globalAlpha = 1;
        const drawX = screenX - w / 2;
        // Bottom-anchor: plant the sprite's base just below the tile-face
        // center so it sits ON the hex (not floating / not covering it).
        const drawY = screenY - h + (HEX_R * 0.20 * zoom) + bob;
        ctx.drawImage(img, drawX, drawY, w, h);

        ctx.restore();
    }
}

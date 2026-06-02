import state from './state.js';
import { hexToPixel } from './hex.js';
import { HEX_R, TILE_W, TILE_H } from './config.js';
import { tileImages } from './assets.js';

// =============================================================================
// Standing-structure layer for the "Aurelia" colony on the live map.
// Renders the PixelEngine whimsical-space sprites (assets/island3/*, already
// re-pixelated to the map's chunky pitch) bottom-anchored on Aurelia's tiles,
// using the EXACT same camera transform as drawAllTiles / drawDecorations.
// Only tiles with owner_id === 'aurelia' are touched.
// =============================================================================

const DIR = 'assets/island3/';

// key -> { file, size (in HEX_R units), themed glow rgb }
const STRUCT = {
  keep:    { file: 'bld_keep.png',      size: 1.18, glow: [255, 206, 107] },
  reactor: { file: 'bld_reactor.png',   size: 1.00, glow: [ 93, 255, 150] },
  lab:     { file: 'bld_lab.png',       size: 1.00, glow: [120, 230, 255] },
  forge:   { file: 'bld_forge.png',     size: 1.00, glow: [255, 140,  60] },
  spire:   { file: 'bld_spire.png',     size: 0.94, glow: [255,  80,  90] },
  castle:  { file: 'pe_test_castle.png', size: 1.06, glow: [150, 130, 255] },
  grove:   { file: 'bld_grove.png',     size: 0.64, glow: [ 90, 235, 170] },
  market:  { file: 'bld_market.png',    size: 1.35, glow: [255, 198, 120], shadow: { rx: 0.46, ry: 0.22, dy: -0.12, a: 0.40 } },
  water:   { file: 'bld_water.png',     size: 1.05, glow: [ 80, 200, 255], flat: true },
  // Hand-made village diorama island, placed as-is (bg removed). Self-contained
  // floating island: no drop shadow, smoothed so its high-res art downscales clean.
  isle_village: { file: 'isle_village.png', size: 2.6, glow: [0, 0, 0], noShadow: true, smooth: true },
};

const IMG = {};
Object.entries(STRUCT).forEach(([k, s]) => { const i = new Image(); i.src = DIR + s.file; IMG[k] = i; });

// Rock underside drawn beneath each owned hex so tiles read as floating blocks.
const tileBaseImg = new Image();
tileBaseImg.src = DIR + 'hex_base.png';

/**
 * Draw a rock underside under every owned tile (back-to-front). Called BEFORE
 * drawAllTiles, so each tile covers its own base's hex-top and the tile in front
 * covers the rock — meaning only the RIM tiles show their floating underside.
 */
export function drawTileBases() {
  const { ctx, cameraX, cameraY, zoom, canvas, mapData } = state;
  if (!ctx || !mapData || !tileBaseImg.complete || !tileBaseImg.naturalWidth) return;
  const list = mapData.filter((t) => t.owner_id).sort((a, b) => (a.r - b.r) || (a.q - b.q));
  ctx.save();
  ctx.imageSmoothingEnabled = false;
  for (const t of list) {
    const pos = hexToPixel(t.q, t.r);
    const sx = (pos.x - cameraX) * zoom + canvas.width / 2;
    const sy = (pos.y - cameraY) * zoom + canvas.height / 2;
    if (sx < -250 || sx > canvas.width + 250 || sy < -250 || sy > canvas.height + 250) continue;
    const w = TILE_W * zoom * 1.06;
    const h = w * (tileBaseImg.naturalHeight / tileBaseImg.naturalWidth);
    // seat the base's hex-top under the tile centre so the rock/roots show below.
    ctx.drawImage(tileBaseImg, sx - w / 2, sy - h * 0.22, w, h);
  }
  ctx.restore();
}

// Current placement list: { q, r, key }.
let placements = [];
// Per-emitter particle state (rising embers / sparks), keyed by "q,r,key".
const emitters = new Map();

// Per-sprite "visual base" fraction (0..1 of height): the row where the
// building's mass actually bottoms out. Tapered isometric buildings narrow to a
// front-corner tip, so seating the contact shadow at the lowest pixel leaves the
// body hovering above it. We scan the alpha profile once and seat the shadow at
// the real base instead.
const baseFracCache = new Map();
function baseFrac(key, img) {
  if (baseFracCache.has(key)) return baseFracCache.get(key);
  let frac = 0.93;
  try {
    const c = document.createElement('canvas');
    c.width = img.naturalWidth; c.height = img.naturalHeight;
    const g = c.getContext('2d'); g.drawImage(img, 0, 0);
    const { data } = g.getImageData(0, 0, c.width, c.height);
    const W = c.width, H = c.height, rowW = new Array(H).fill(0);
    let maxW = 1;
    for (let y = 0; y < H; y++) {
      let n = 0;
      for (let x = 0; x < W; x++) if (data[(y * W + x) * 4 + 3] > 60) n++;
      rowW[y] = n; if (n > maxW) maxW = n;
    }
    // lowest row still at >=50% of the widest row = where the solid body ends
    for (let y = H - 1; y >= 0; y--) { if (rowW[y] >= 0.5 * maxW) { frac = (y + 1) / H; break; } }
  } catch (e) { /* canvas read failed — keep default */ }
  baseFracCache.set(key, frac);
  return frac;
}

// Pixelated drop shadow: fill an ellipse at low resolution, hard-threshold its
// alpha, then NEAREST-upscale so the edges are chunky blocks that match the
// sprites (a clean anti-aliased ellipse looks wrong on a pixel-art map). `px` =
// on-screen size of one shadow pixel (set to the building's pixel size).
const _shCv = document.createElement('canvas');
const _shCx = _shCv.getContext('2d', { willReadFrequently: true });
function pixelShadow(ctx, cx, cy, rx, ry, alpha, px) {
  px = Math.max(2, px);
  const ow = Math.max(4, Math.round((rx * 2) / px));
  const oh = Math.max(3, Math.round((ry * 2) / px));
  _shCv.width = ow; _shCv.height = oh;
  _shCx.clearRect(0, 0, ow, oh);
  _shCx.fillStyle = '#000';
  _shCx.beginPath();
  _shCx.ellipse(ow / 2, oh / 2, ow / 2 - 0.5, oh / 2 - 0.5, 0, 0, Math.PI * 2);
  _shCx.fill();
  const id = _shCx.getImageData(0, 0, ow, oh);
  const d = id.data;
  for (let i = 3; i < d.length; i += 4) d[i] = d[i] > 110 ? 255 : 0; // hard edges
  _shCx.putImageData(id, 0, 0);
  ctx.save();
  ctx.globalAlpha = alpha;
  ctx.imageSmoothingEnabled = false;
  ctx.drawImage(_shCv, Math.round(cx - rx), Math.round(cy - ry), ow * px, oh * px);
  ctx.restore();
}

// Explicit hand-placed layout: tile "q,r" -> structure. Spread across the
// island; change a single coordinate to move one building. A structure is only
// drawn if Aurelia actually owns that tile.
const LAYOUT = {
  '-6,1': 'keep',      // seat — centre
  '-5,-1': 'castle',   // north
  '-8,1': 'reactor',   // west
  '-4,0': 'market',    // east (market moved here)
  '-7,3': 'spire',     // south-west
  // crystal groves around the edges
  '-6,-1': 'grove',
  '-4,1': 'grove',
  '-8,3': 'grove',
  '-6,3': 'grove',
};

// Free-floating placements at arbitrary coords (not gated on ownership).
const FREE = [
  { q: -6, r: -2, key: 'isle_village' },
];

// Multi-element compositions: several sprites arranged on a SINGLE tile.
// ox/oy = offset from the tile centre in HEX_R units; scale = ×def.size.
const COMPOSITION = {
  '-5,1': [
    { key: 'water',  ox: 0.00, oy: -0.08, scale: 1.00 }, // pool in the middle (flat, under), set back
    { key: 'forge',  ox: -0.34, oy: -0.06, scale: 0.52 }, // back-left corner
    { key: 'lab',    ox: 0.12, oy: -0.34, scale: 0.52 }, // top (back) of the tile
  ],
};

// Pools (the bld_water sprite) sat flat on Everbloom's GREEN (earthtilecorrect)
// tiles. Greens are everbloomSprite indices 0,1,4 -> hash%6 in {0,1,4}; a second
// hash decides which of those greens actually gets a pool ("some pools").
export function drawEverbloomPools() {
  const { ctx, cameraX, cameraY, zoom, canvas, mapData } = state;
  const img = IMG.water;
  if (!ctx || !mapData || !img || !img.complete || !img.naturalWidth) return;
  ctx.save();
  ctx.imageSmoothingEnabled = false;
  for (const t of mapData) {
    if (t.owner_id !== 'everbloom') continue;
    const mod = Math.abs((t.q * 73856093) ^ (t.r * 19349663)) % 6;
    if (mod !== 0 && mod !== 1 && mod !== 4) continue;                       // green tiles only
    if (Math.abs((t.q * 19349663) ^ (t.r * 83492791)) % 100 > 55) continue;  // only some of them
    const pos = hexToPixel(t.q, t.r);
    const sx = (pos.x - cameraX) * zoom + canvas.width / 2;
    const sy = (pos.y - cameraY) * zoom + canvas.height / 2;
    if (sx < -200 || sx > canvas.width + 200 || sy < -200 || sy > canvas.height + 200) continue;
    const w = HEX_R * 0.72 * zoom;
    const ih = w * (img.naturalHeight / img.naturalWidth);
    ctx.drawImage(img, sx - w / 2, sy - ih / 2 + HEX_R * 0.06 * zoom, w, ih);
  }
  ctx.restore();
}

// EXPERIMENT: one hex tile blown up 6x at an open coord, with a few generated
// buildings placed on top (offsets/scale as fractions of the big hex).
const BIG_HEX = { q: 2, r: 6, scale: 3, tile: 'earthtilecorrect' };
const BIG_ITEMS = [
  { key: 'keep',   ox: 0.00, oy: -0.18, s: 1.30 },
  { key: 'market', ox: 0.30, oy: 0.06,  s: 1.15 },
  { key: 'forge',  ox: -0.32, oy: 0.10, s: 1.10 },
  { key: 'lab',    ox: 0.08, oy: 0.30,  s: 1.00 },
  { key: 'spire',  ox: -0.14, oy: -0.02, s: 1.00 },
];
export function drawBigHex() {
  const { ctx, cameraX, cameraY, zoom, canvas } = state;
  const img = tileImages[BIG_HEX.tile];
  if (!ctx || !img || !img.complete || !img.naturalWidth) return;
  const pos = hexToPixel(BIG_HEX.q, BIG_HEX.r);
  const sx = (pos.x - cameraX) * zoom + canvas.width / 2;
  const sy = (pos.y - cameraY) * zoom + canvas.height / 2;
  const w = TILE_W * BIG_HEX.scale * zoom;
  const h = TILE_H * BIG_HEX.scale * zoom;
  ctx.save();
  ctx.imageSmoothingEnabled = false;
  ctx.drawImage(img, sx - w / 2, sy - h / 2, w, h);
  // buildings on top, depth-sorted by oy (back to front)
  for (const it of [...BIG_ITEMS].sort((a, b) => a.oy - b.oy)) {
    const def = STRUCT[it.key], sImg = IMG[it.key];
    if (!def || !sImg || !sImg.complete || !sImg.naturalWidth) continue;
    const ix = sx + it.ox * w * 0.5;
    const baseY = sy + it.oy * h * 0.5;
    const sw = HEX_R * def.size * it.s * zoom;
    const sh = sw * (sImg.naturalHeight / sImg.naturalWidth);
    // soft contact shadow
    ctx.globalAlpha = 0.3; ctx.fillStyle = '#000';
    ctx.beginPath(); ctx.ellipse(ix, baseY - sh * 0.04, sw * 0.34, sw * 0.12, 0, 0, Math.PI * 2); ctx.fill();
    ctx.globalAlpha = 1;
    ctx.drawImage(sImg, ix - sw / 2, baseY - sh, sw, sh);
  }
  ctx.restore();
}

export function decorateAurelia(mapData) {
  placements = [];
  if (!mapData) return;
  const owned = new Set(
    mapData.filter((t) => t.owner_id === 'aurelia').map((t) => `${t.q},${t.r}`)
  );
  for (const [coord, key] of Object.entries(LAYOUT)) {
    if (!owned.has(coord)) continue;
    const [q, r] = coord.split(',').map(Number);
    placements.push({ q, r, key });
  }
  // multi-element compositions on single tiles
  for (const [coord, parts] of Object.entries(COMPOSITION)) {
    if (!owned.has(coord)) continue;
    const [q, r] = coord.split(',').map(Number);
    for (const p of parts) {
      placements.push({ q, r, key: p.key, ox: p.ox, oy: p.oy, scaleMul: p.scale, flat: !!STRUCT[p.key].flat });
    }
  }
  // free-floating islands (any coord)
  for (const f of FREE) {
    placements.push({ q: f.q, r: f.r, key: f.key, noShadow: !!STRUCT[f.key].noShadow });
  }
}

/**
 * Draw Aurelia's structures, depth-sorted back-to-front, bottom-anchored on the
 * hex with a themed glow halo + soft ground shadow.
 */
export function drawStructures() {
  const { ctx, cameraX, cameraY, zoom, canvas, time } = state;
  if (!ctx || placements.length === 0) return;

  const list = placements.slice().sort((a, b) => {
    const fa = a.flat ? 0 : 1, fb = b.flat ? 0 : 1;   // flats (water) draw first / under
    if (fa !== fb) return fa - fb;
    return ((a.r + (a.oy || 0)) - (b.r + (b.oy || 0))) || (a.q - b.q);
  });

  for (const d of list) {
    const img = IMG[d.key];
    if (!img || !img.complete || !img.naturalWidth) continue;
    const def = STRUCT[d.key];

    const pos = hexToPixel(d.q, d.r);
    const screenX = (pos.x - cameraX) * zoom + canvas.width / 2 + (d.ox || 0) * HEX_R * zoom;
    const screenY = (pos.y - cameraY) * zoom + canvas.height / 2 + (d.oy || 0) * HEX_R * zoom;
    if (screenX < -250 || screenX > canvas.width + 250 ||
        screenY < -250 || screenY > canvas.height + 250) continue;

    const w = HEX_R * def.size * (d.scaleMul || 1) * zoom;
    const h = w * (img.naturalHeight / img.naturalWidth);

    // Flat elements (water) lie on the ground: centred on the point, no glow,
    // no drop shadow, drawn under the standing structures.
    if (def.flat) {
      ctx.save();
      ctx.imageSmoothingEnabled = false;
      ctx.drawImage(img, screenX - w / 2, screenY - h / 2, w, h);
      ctx.restore();
      continue;
    }

    const baseY = screenY + HEX_R * 0.20 * zoom;   // base planted on the tile face
    const drawX = screenX - w / 2, drawY = baseY - h;
    const [gr, gg, gb] = def.glow;
    const pulse = 0.5 + Math.sin((time || 0) * 0.05 + (d.q * 1.7 + d.r * 1.1)) * 0.5;

    ctx.save();
    ctx.imageSmoothingEnabled = false;

    // Subtle themed glow ONLY for light-emitting structures — a glow halo on a
    // plain building reads as an aura that makes it look like it's floating.
    const emits = (d.key === 'forge' || d.key === 'reactor' || d.key === 'lab');
    if (emits) {
      ctx.globalCompositeOperation = 'screen';
      const gcy = baseY - h * 0.5;
      const base = 0.07 + pulse * 0.06;
      // stack 3 radii (tight->wide, bright->faint) so the halo actually radiates
      for (const [rmul, amul] of [[0.6, 1], [1.0, 0.42], [1.5, 0.16]]) {
        const gR = w * rmul;
        const g = ctx.createRadialGradient(screenX, gcy, 0, screenX, gcy, gR);
        g.addColorStop(0, `rgba(${gr},${gg},${gb},${base * amul})`);
        g.addColorStop(0.6, `rgba(${gr},${gg},${gb},${base * amul * 0.35})`);
        g.addColorStop(1, 'transparent');
        ctx.fillStyle = g;
        ctx.beginPath(); ctx.arc(screenX, gcy, gR, 0, Math.PI * 2); ctx.fill();
      }
      ctx.globalCompositeOperation = 'source-over';
    }

    // Footprint contact shadow seated at the sprite's real visual base (per-sprite).
    // Defaults suit most buildings; an optional per-structure `shadow` override
    // tunes shape (the wide isometric market wants a rounder pool reaching back).
    if (!def.noShadow) {
      const sh = def.shadow || { rx: 0.40, ry: 0.115, dy: 0, a: 0.36 };
      const shY = drawY + h * baseFrac(d.key, img) + h * sh.dy;
      pixelShadow(ctx, screenX, shY, w * sh.rx, w * sh.ry, sh.a, w / img.naturalWidth);
    }

    ctx.imageSmoothingEnabled = !!def.smooth;
    ctx.drawImage(img, drawX, drawY, w, h);

    // Rising embers (forge) / sparks (reactor), drifting up from the top.
    if (d.key === 'forge' || d.key === 'reactor') {
      const ek = `${d.q},${d.r},${d.key}`;
      let parts = emitters.get(ek);
      if (!parts) {
        parts = Array.from({ length: 16 }, () => ({
          ox: (Math.random() - 0.5) * 0.55,
          v: 0.3 + Math.random() * 0.7,
          sz: 1 + Math.random() * 1.6,
          life: Math.random(),
        }));
        emitters.set(ek, parts);
      }
      const col = d.key === 'reactor' ? [120, 255, 170] : [255, 150, 70];
      const originY = drawY + h * 0.08;   // smokestack tip / core top
      const rise = h * 1.05;
      ctx.globalCompositeOperation = 'screen';
      for (const p of parts) {
        p.life += 0.006 * p.v;
        if (p.life > 1) p.life -= 1;
        const py = originY - p.life * rise;
        const px = screenX + p.ox * w * 0.5 + Math.sin((p.life + p.ox) * 6) * 4 * zoom;
        // peak brightness mid-flight, where the ember has cleared the glow halo
        const a = Math.sin(p.life * Math.PI) * 0.95;
        const s = Math.max(1, p.sz * zoom);
        ctx.fillStyle = `rgba(${col[0]},${col[1]},${col[2]},${a})`;
        ctx.fillRect(px, py, s, s);
      }
      ctx.globalCompositeOperation = 'source-over';
    }

    ctx.restore();
  }
}

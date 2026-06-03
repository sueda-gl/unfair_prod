import state from './state.js';
import {
    TILE_W, TILE_H, HEX_R, HEX_W,
    HEX_PACK_X, HEX_PACK_Y, TILE_SCALE_UP,
    PLANET_FRAME_COUNT, PLANET_FPS, PLANET_FRAME_W, PLANET_FRAME_H,
} from './config.js';
import { hexToPixel, hexPath, hexToRgb, pixelToHex } from './hex.js';
import { TILES } from './tiles.js';
import { getAgentColor } from './agents.js';
import { tileImages, planetSpriteSheet } from './assets.js';

let planetFrameIdx = 0;
let planetFrameTimer = 0;

// Fixed dark starfield backdrop. Covers the canvas; static, so no
// repeating/parallax weirdness.
const bgStars = new Image();
bgStars.src = 'assets/bg-stars4.png';

// The starfield + vignette are STATIC (depend only on canvas size), so compose
// them ONCE into an offscreen canvas and blit that each frame — instead of
// rescaling the ~2MB image and rebuilding a full-screen gradient 60×/second.
let bgCache = null;
let bgCacheKey = '';
function buildBgCache(w, h) {
    const c = (bgCache && bgCache.width === w && bgCache.height === h) ? bgCache : document.createElement('canvas');
    c.width = w; c.height = h;
    const g = c.getContext('2d');
    g.fillStyle = '#05060c';
    g.fillRect(0, 0, w, h);
    if (!window.HIDE_STARFIELD && bgStars.complete && bgStars.naturalWidth) {
        const iw = bgStars.naturalWidth, ih = bgStars.naturalHeight;
        const s = Math.max(w / iw, h / ih);
        const dw = iw * s, dh = ih * s;
        g.imageSmoothingEnabled = false;
        g.drawImage(bgStars, (w - dw) / 2, (h - dh) / 2, dw, dh);
    }
    const cx = w / 2, cy = h / 2;
    const vg = g.createRadialGradient(cx, cy, Math.min(w, h) * 0.26, cx, cy, Math.max(w, h) * 0.62);
    vg.addColorStop(0, 'transparent');
    vg.addColorStop(0.55, 'rgba(2,3,8,0.65)');
    vg.addColorStop(1, '#000000');   // pure black corners
    g.fillStyle = vg;
    g.fillRect(0, 0, w, h);
    return c;
}

export function drawStars() {
    const { ctx, canvas } = state;
    const w = canvas.width, h = canvas.height;
    // rebuild only on resize or once the starfield image finishes loading
    const ready = (!window.HIDE_STARFIELD && bgStars.complete && bgStars.naturalWidth) ? 1 : 0;
    const key = `${w}x${h}x${ready}`;
    if (key !== bgCacheKey) { bgCache = buildBgCache(w, h); bgCacheKey = key; }
    ctx.drawImage(bgCache, 0, 0);
    ctx.imageSmoothingEnabled = false;   // preserve prior side-effect for crisp tiles/sprites
}

export function drawPlanet(dt) {
    if (!planetSpriteSheet.complete || !planetSpriteSheet.naturalWidth) return;
    const { ctx, canvas, cameraX, cameraY } = state;

    planetFrameTimer += dt;
    if (planetFrameTimer >= 1 / PLANET_FPS) {
        planetFrameTimer -= 1 / PLANET_FPS;
        planetFrameIdx = (planetFrameIdx + 1) % PLANET_FRAME_COUNT;
    }

    const size = 260;
    const baseX = canvas.width * 0.65 - cameraX * 0.08;
    const baseY = canvas.height * 0.12 - cameraY * 0.08;

    ctx.save();
    ctx.globalAlpha = 0.55;
    ctx.imageSmoothingEnabled = false;
    ctx.drawImage(
        planetSpriteSheet,
        planetFrameIdx * PLANET_FRAME_W, 0, PLANET_FRAME_W, PLANET_FRAME_H,
        baseX - size / 2, baseY - size / 2, size, size
    );
    ctx.restore();
}

export function drawUnclaimedBackground() {
    const { ctx, canvas, cameraX, cameraY, zoom, time, occupiedCells } = state;
    if (!occupiedCells) return;

    ctx.save();
    const pulse = 0.09 + Math.sin(time * 0.02) * 0.025;
    const halfW = canvas.width / (2 * zoom);
    const halfH = canvas.height / (2 * zoom);
    const rowStep = HEX_R * 1.5 * HEX_PACK_Y;
    const colStep = HEX_W * HEX_PACK_X;

    const rMin = Math.floor((cameraY - halfH) / rowStep) - 2;
    const rMax = Math.ceil((cameraY + halfH) / rowStep) + 2;
    const qMin = Math.floor((cameraX - halfW) / colStep) - 2;
    const qMax = Math.ceil((cameraX + halfW) / colStep) + 2;

    for (let r = rMin; r <= rMax; r++) {
        for (let q = qMin; q <= qMax; q++) {
            if (occupiedCells.has(`${q},${r}`)) continue;

            const pos = hexToPixel(q, r);
            const screenX = (pos.x - cameraX) * zoom + canvas.width / 2;
            const screenY = (pos.y - cameraY) * zoom + canvas.height / 2;
            if (screenX < -120 || screenX > canvas.width + 120 ||
                screenY < -120 || screenY > canvas.height + 120) continue;

            ctx.save();
            ctx.translate(screenX, screenY);
            ctx.scale(zoom, zoom);
            hexPath(ctx, 0, 0, HEX_R * 0.92);
            ctx.fillStyle = 'rgba(20, 80, 120, 0.03)';
            ctx.fill();
            ctx.strokeStyle = `rgba(120, 235, 255, ${pulse})`;
            ctx.lineWidth = 1.5;
            ctx.stroke();
            hexPath(ctx, 0, 0, HEX_R * 0.92);
            ctx.strokeStyle = `rgba(0, 255, 204, ${pulse * 0.3})`;
            ctx.lineWidth = 2.6;
            ctx.stroke();
            ctx.restore();
        }
    }
    ctx.restore();
}

// TILE_WASH is a constant global tint applied to every tile. Baking it into a
// cached offscreen copy of each tile ONCE avoids setting ctx.filter per tile per
// frame (one of the most expensive 2D-canvas ops). Output is visually identical.
const washedTiles = {};
function washedTile(key, img) {
    let c = washedTiles[key];
    if (c) return c;
    c = document.createElement('canvas');
    c.width = img.naturalWidth; c.height = img.naturalHeight;
    const g = c.getContext('2d');
    g.filter = window.TILE_WASH;
    g.drawImage(img, 0, 0);
    washedTiles[key] = c;
    return c;
}

function drawTileSprite(tileName, cx, cy, sizeMul = 1) {
    const { ctx } = state;
    const tileDef = TILES[tileName];
    if (!tileDef) return;

    let key = '';
    if (Array.isArray(tileDef)) {
        key = `${tileDef[0]}_${tileDef[1]}`;
    } else {
        key = tileDef;
    }
    const img = tileImages[key];
    if (!img || !img.complete || !img.naturalWidth) return;

    const scale = (TILE_SCALE_UP[key] || 1) * sizeMul;
    const w = TILE_W * scale;
    const h = TILE_H * scale;
    const dx = cx - w / 2, dy = cy - h / 2;
    const f = state.tileFilter;
    const hasDyn = f && (f.hue || f.sat !== 100 || f.bright !== 100);
    if (hasDyn) {
        // dev tilecolor tool active → per-draw filter (rare; composes the wash too)
        let filt = `hue-rotate(${f.hue}deg) saturate(${f.sat}%) brightness(${f.bright}%)`;
        if (window.TILE_WASH) filt += ` ${window.TILE_WASH}`;
        ctx.filter = filt;
        ctx.drawImage(img, dx, dy, w, h);
        ctx.filter = 'none';
    } else if (window.TILE_WASH) {
        // common case: draw the once-baked washed copy → no per-tile ctx.filter
        ctx.drawImage(washedTile(key, img), dx, dy, w, h);
    } else {
        ctx.drawImage(img, dx, dy, w, h);
    }
}

// Cached per-owner glow gradient (alpha=1 baseline; the animated alpha is applied
// via ctx.globalAlpha at draw time). Reused across tiles & frames — same context,
// and the local geometry is identical for every tile (centre 0,0, constant radii).
const glowGradCache = {};
function glowGrad(ctx, ownerColor, rgb) {
    let g = glowGradCache[ownerColor];
    if (g) return g;
    g = ctx.createRadialGradient(0, 0, HEX_R * 0.2, 0, 0, HEX_R * 1.2);
    g.addColorStop(0, `rgba(${rgb.r}, ${rgb.g}, ${rgb.b}, 0.15)`);
    g.addColorStop(0.6, `rgba(${rgb.r}, ${rgb.g}, ${rgb.b}, 0.05)`);
    g.addColorStop(1, `rgba(${rgb.r}, ${rgb.g}, ${rgb.b}, 0)`);
    glowGradCache[ownerColor] = g;
    return g;
}

function drawTileLighting(tile, cx, cy) {
    const { ctx, time } = state;
    const ownerColor = tile.owner_id ? getAgentColor(tile.owner_id) : '#4cc9f0';
    const rgb = hexToRgb(ownerColor);

    const distFromCenter = Math.hypot(tile.q, tile.r);
    const wave = Math.sin(time * 0.08 - distFromCenter * 0.4);
    const pulse = 0.2 + (wave * 0.5 + 0.5) * 0.15;
    const glitch = Math.random() > 0.995 ? 0.3 : 0;
    const alpha = Math.min(1, pulse + glitch);

    ctx.save();
    ctx.globalCompositeOperation = 'screen';

    hexPath(ctx, cx, cy, HEX_R * 0.88);
    ctx.strokeStyle = `rgba(${rgb.r}, ${rgb.g}, ${rgb.b}, ${Math.max(0.15, alpha * 0.5)})`;
    ctx.lineWidth = 1.5;
    ctx.stroke();

    // glow: reuse the cached per-owner gradient, animate brightness via globalAlpha
    // (stops are baked at the alpha=1 baseline, so globalAlpha=alpha reproduces the
    // original alpha*0.15 / alpha*0.05 stops exactly). Centre is 0,0 (see drawAllTiles).
    ctx.globalAlpha = alpha;
    ctx.fillStyle = glowGrad(ctx, ownerColor, rgb);
    ctx.beginPath();
    ctx.arc(cx, cy, HEX_R * 1.2, 0, Math.PI * 2);
    ctx.fill();
    ctx.globalAlpha = 1;

    // Fortification: brighter core for fortified tiles
    if (tile.fortification > 0) {
        const fortAlpha = Math.min(0.6, tile.fortification * 0.05);
        const fgrad = ctx.createRadialGradient(cx, cy, 0, cx, cy, HEX_R * 0.5);
        fgrad.addColorStop(0, `rgba(255, 255, 255, ${fortAlpha})`);
        fgrad.addColorStop(0.5, `rgba(${rgb.r}, ${rgb.g}, ${rgb.b}, ${fortAlpha * 0.5})`);
        fgrad.addColorStop(1, `rgba(${rgb.r}, ${rgb.g}, ${rgb.b}, 0)`);
        ctx.fillStyle = fgrad;
        ctx.beginPath();
        ctx.arc(cx, cy, HEX_R * 0.5, 0, Math.PI * 2);
        ctx.fill();
    }

    // Capital: pulsing star
    if (tile.is_capital) {
        const capPulse = 0.5 + Math.sin(time * 0.15) * 0.3;
        ctx.fillStyle = `rgba(255, 255, 180, ${capPulse})`;
        ctx.beginPath();
        ctx.arc(cx, cy - HEX_R * 0.3, 4, 0, Math.PI * 2);
        ctx.fill();
    }

    ctx.restore();
}

export function drawAllTiles() {
    const { ctx, cameraX, cameraY, zoom, canvas, mapData } = state;
    if (!mapData) return;

    // draw back-to-front (top→bottom) so front tiles overlap those behind — terrain depth
    const items = mapData.map(hex => ({ hex, pos: hexToPixel(hex.q, hex.r) }));
    items.sort((a, b) => a.pos.y - b.pos.y);

    items.forEach(({ hex, pos }) => {
        const screenX = (pos.x - cameraX) * zoom + canvas.width / 2;
        const screenY = (pos.y - cameraY) * zoom + canvas.height / 2;

        if (screenX < -200 || screenX > canvas.width + 200 ||
            screenY < -200 || screenY > canvas.height + 200) return;

        ctx.save();
        ctx.translate(screenX, screenY);
        ctx.scale(zoom, zoom);
        drawTileSprite(hex.tile, 0, 0);
        drawTileLighting(hex, 0, 0);
        ctx.restore();
    });
}

export function drawTerritoryLabels() {
    if (window.HIDE_LABELS) return;
    const { ctx, cameraX, cameraY, zoom, canvas, mapData } = state;
    if (!mapData) return;

    const ownerCenters = new Map();
    mapData.forEach(tile => {
        if (!tile.owner_id) return;
        if (!ownerCenters.has(tile.owner_id)) {
            ownerCenters.set(tile.owner_id, { sumQ: 0, sumR: 0, count: 0, name: tile.owner_name });
        }
        const c = ownerCenters.get(tile.owner_id);
        c.sumQ += tile.q;
        c.sumR += tile.r;
        c.count++;
    });

    ownerCenters.forEach((center, ownerId) => {
        const avgQ = center.sumQ / center.count;
        const avgR = center.sumR / center.count;
        const labelPos = hexToPixel(avgQ, avgR - 1.5);
        const screenX = (labelPos.x - cameraX) * zoom + canvas.width / 2;
        const screenY = (labelPos.y - cameraY) * zoom + canvas.height / 2;

        const color = getAgentColor(ownerId);
        const text = (center.name || ownerId.slice(0, 10)).toUpperCase();
        const subtext = `${center.count} tiles`;

        ctx.save();
        ctx.font = 'bold 24px Courier New';
        ctx.textAlign = 'center';

        const w = Math.max(ctx.measureText(text).width, 80) + 50;
        const h = 70;

        ctx.translate(screenX, screenY);
        const labelScale = Math.max(zoom, 0.4);
        ctx.scale(labelScale, labelScale);

        ctx.fillStyle = 'rgba(5, 10, 20, 0.8)';
        ctx.beginPath();
        ctx.moveTo(-w/2, -h/2);
        ctx.lineTo(w/2 - 16, -h/2);
        ctx.lineTo(w/2, -h/2 + 16);
        ctx.lineTo(w/2, h/2);
        ctx.lineTo(-w/2 + 16, h/2);
        ctx.lineTo(-w/2, h/2 - 16);
        ctx.closePath();
        ctx.fill();
        ctx.strokeStyle = color;
        ctx.lineWidth = 2;
        ctx.stroke();

        ctx.fillStyle = color;
        ctx.fillRect(-w/2, -h/2, 4, 16);
        ctx.fillRect(w/2 - 4, h/2 - 16, 4, 16);

        ctx.shadowColor = color;
        ctx.shadowBlur = 10;
        ctx.fillStyle = '#ffffff';
        ctx.fillText(text, 0, -6);

        ctx.font = '16px Courier New';
        ctx.fillStyle = color;
        ctx.shadowBlur = 0;
        ctx.fillText(subtext, 0, 20);

        ctx.restore();
    });
}

export function getHexAtMouse() {
    const { mouseScreen, canvas, cameraX, cameraY, zoom } = state;
    const worldMouseX = cameraX + (mouseScreen.x - canvas.width / 2) / zoom;
    const worldMouseY = cameraY + (mouseScreen.y - canvas.height / 2) / zoom;

    const approx = pixelToHex(worldMouseX, worldMouseY);
    const key = `${approx.q},${approx.r}`;
    // Check owned tiles first, then fall back to allTilesLookup for unclaimed
    return state.mapLookup?.get(key) || state.allTilesLookup?.get(key) || null;
}

export function drawSelectionCursor() {
    if (!state.hoveredHex) return;
    const { ctx, cameraX, cameraY, zoom, time, canvas } = state;
    const hex = state.hoveredHex;

    const pos = hexToPixel(hex.q, hex.r);
    const screenX = (pos.x - cameraX) * zoom + canvas.width / 2;
    const screenY = (pos.y - cameraY) * zoom + canvas.height / 2;

    ctx.save();
    ctx.translate(screenX, screenY);
    ctx.scale(zoom, zoom);
    const pulse = 1 + Math.sin(time * 0.2) * 0.1;
    const r = HEX_R * 1.0;
    ctx.strokeStyle = '#ffffff';
    ctx.lineWidth = 2;
    ctx.shadowColor = '#00ffcc';
    ctx.shadowBlur = 10;
    ctx.beginPath();
    for (let i = 0; i < 6; i++) {
        const angle = (i * 60 - 30) * Math.PI / 180;
        const p1x = (r * pulse) * Math.cos(angle - 0.2);
        const p1y = (r * pulse) * Math.sin(angle - 0.2);
        const p2x = (r * pulse) * Math.cos(angle);
        const p2y = (r * pulse) * Math.sin(angle);
        const p3x = (r * pulse) * Math.cos(angle + 0.2);
        const p3y = (r * pulse) * Math.sin(angle + 0.2);
        ctx.moveTo(p1x, p1y);
        ctx.lineTo(p2x, p2y);
        ctx.lineTo(p3x, p3y);
    }
    ctx.stroke();
    ctx.restore();

    // Tooltip
    ctx.save();
    ctx.translate(screenX, screenY - (HEX_R * zoom) - 22);
    const ownerText = hex.owner_name || 'Unclaimed';
    const affinityText = hex.affinity === 'unknown' ? '???' : (hex.affinity || '-');
    const label = `(${hex.q},${hex.r}) ${ownerText} | ${affinityText}` +
        (hex.fortification > 0 ? ` | Fort:${hex.fortification}` : '') +
        (hex.is_capital ? ' [CAPITAL]' : '');
    ctx.font = '10px Courier New';
    const w = ctx.measureText(label).width + 12;
    ctx.fillStyle = 'rgba(0, 0, 0, 0.85)';
    ctx.fillRect(-w / 2, -13, w, 18);
    ctx.strokeStyle = '#00ffcc';
    ctx.lineWidth = 1;
    ctx.strokeRect(-w / 2, -13, w, 18);
    ctx.fillStyle = '#00ffcc';
    ctx.textAlign = 'center';
    ctx.fillText(label, 0, 0);
    ctx.restore();
}

export function drawLoadingScreen() {
    const { ctx, canvas, time, loadedCount, totalAssets } = state;
    const pulse = 0.5 + Math.sin(time * 0.1) * 0.5;
    ctx.save();
    ctx.fillStyle = `rgba(0, 255, 204, ${pulse})`;
    ctx.font = 'bold 20px Courier New';
    ctx.textAlign = 'center';
    ctx.shadowColor = '#00ffcc';
    ctx.shadowBlur = 10;
    ctx.fillText('INITIALIZING STATION ZERO...', canvas.width / 2, canvas.height / 2);
    const barW = 300;
    const barH = 6;
    const progress = totalAssets > 0 ? loadedCount / totalAssets : 0;
    ctx.strokeStyle = '#004433';
    ctx.lineWidth = 2;
    ctx.strokeRect(canvas.width / 2 - barW / 2, canvas.height / 2 + 30, barW, barH);
    ctx.fillStyle = '#00ffcc';
    ctx.shadowBlur = 5;
    ctx.fillRect(canvas.width / 2 - barW / 2 + 2, canvas.height / 2 + 32, (barW - 4) * progress, barH - 4);
    ctx.font = '12px Courier New';
    ctx.fillStyle = '#008866';
    ctx.fillText(`ASSETS: ${loadedCount} / ${totalAssets}`, canvas.width / 2, canvas.height / 2 + 60);
    ctx.restore();
}

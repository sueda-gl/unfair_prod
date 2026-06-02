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

export function drawStars() {
    const { ctx, canvas } = state;
    // Dark starfield image, scaled to COVER the canvas (corners crop off any
    // reference UI remnants). Static — no repeating/parallax artifacts.
    ctx.fillStyle = '#05060c';
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    if (!window.HIDE_STARFIELD && bgStars.complete && bgStars.naturalWidth) {
        const iw = bgStars.naturalWidth, ih = bgStars.naturalHeight;
        const s = Math.max(canvas.width / iw, canvas.height / ih);
        const dw = iw * s, dh = ih * s;
        ctx.imageSmoothingEnabled = false;
        ctx.drawImage(bgStars, (canvas.width - dw) / 2, (canvas.height - dh) / 2, dw, dh);
    }
    // Vignette: fade the backdrop to dark at the edges/corners so it starts and
    // ends in darkness (seamless, no visible image boundary; focuses the centre).
    const cx = canvas.width / 2, cy = canvas.height / 2;
    const vg = ctx.createRadialGradient(cx, cy, Math.min(canvas.width, canvas.height) * 0.26,
        cx, cy, Math.max(canvas.width, canvas.height) * 0.62);
    vg.addColorStop(0, 'transparent');
    vg.addColorStop(0.55, 'rgba(2,3,8,0.65)');
    vg.addColorStop(1, '#000000');   // pure black corners
    ctx.fillStyle = vg;
    ctx.fillRect(0, 0, canvas.width, canvas.height);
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
    const f = state.tileFilter;
    let filt = '';
    if (f && (f.hue || f.sat !== 100 || f.bright !== 100)) filt = `hue-rotate(${f.hue}deg) saturate(${f.sat}%) brightness(${f.bright}%)`;
    if (window.TILE_WASH) filt = filt ? `${filt} ${window.TILE_WASH}` : window.TILE_WASH;
    if (filt) {
        ctx.filter = filt;
        ctx.drawImage(img, cx - w / 2, cy - h / 2, w, h);
        ctx.filter = 'none';
    } else {
        ctx.drawImage(img, cx - w / 2, cy - h / 2, w, h);
    }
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

    const glowR = HEX_R * 1.2;
    let grad = ctx.createRadialGradient(cx, cy, HEX_R * 0.2, cx, cy, glowR);
    grad.addColorStop(0, `rgba(${rgb.r}, ${rgb.g}, ${rgb.b}, ${alpha * 0.15})`);
    grad.addColorStop(0.6, `rgba(${rgb.r}, ${rgb.g}, ${rgb.b}, ${alpha * 0.05})`);
    grad.addColorStop(1, `rgba(${rgb.r}, ${rgb.g}, ${rgb.b}, 0)`);
    ctx.fillStyle = grad;
    ctx.beginPath();
    ctx.arc(cx, cy, glowR, 0, Math.PI * 2);
    ctx.fill();

    // Fortification: brighter core for fortified tiles
    if (tile.fortification > 0) {
        const fortAlpha = Math.min(0.6, tile.fortification * 0.05);
        grad = ctx.createRadialGradient(cx, cy, 0, cx, cy, HEX_R * 0.5);
        grad.addColorStop(0, `rgba(255, 255, 255, ${fortAlpha})`);
        grad.addColorStop(0.5, `rgba(${rgb.r}, ${rgb.g}, ${rgb.b}, ${fortAlpha * 0.5})`);
        grad.addColorStop(1, `rgba(${rgb.r}, ${rgb.g}, ${rgb.b}, 0)`);
        ctx.fillStyle = grad;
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

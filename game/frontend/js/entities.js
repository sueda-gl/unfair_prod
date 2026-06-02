import state from './state.js';
import { hexToPixel } from './hex.js';
import { HEX_R } from './config.js';

// Live game entities (agent-authored creatures/structures) rendered on tiles.
export const entities = [];
const imgCache = new Map();

function loadImg(url) {
    if (imgCache.has(url)) return imgCache.get(url);
    const img = new Image();
    img.src = url;
    imgCache.set(url, img);
    return img;
}

// Replace the full set (used on initial load / reload).
export function setEntities(list) {
    entities.length = 0;
    (list || []).forEach((e) => {
        e._img = loadImg(e.sprite_url);
        e._spawnT = 1; // already-existing entities skip the spawn pop
        entities.push(e);
    });
}

// Add one entity live (from a WebSocket entity_created event).
export function addEntity(e) {
    if (!e || !e.sprite_url) return;
    e._img = loadImg(e.sprite_url);
    e._spawnT = 0; // animate a little pop-in
    entities.push(e);
}

export function drawEntities() {
    const { ctx, cameraX, cameraY, zoom, canvas, time } = state;
    if (!ctx) return;

    entities.forEach((e) => {
        const img = e._img;
        if (!img || !img.complete || !img.naturalWidth) return;

        const pos = hexToPixel(e.q, e.r);
        const screenX = (pos.x - cameraX) * zoom + canvas.width / 2;
        const screenY = (pos.y - cameraY) * zoom + canvas.height / 2;
        if (screenX < -200 || screenX > canvas.width + 200 ||
            screenY < -200 || screenY > canvas.height + 200) return;

        // Spawn pop: scale up over ~0.5s
        if (e._spawnT === undefined) e._spawnT = 1;
        if (e._spawnT < 1) e._spawnT = Math.min(1, e._spawnT + 0.04);
        const pop = 0.6 + 0.4 * e._spawnT;

        const bob = Math.sin(time * 0.08 + (e.q * 1.3 + e.r * 0.7)) * (HEX_R * 0.05);
        // Preserve the sprite's REAL aspect ratio (the locked pipeline vertical-trims
        // sprites, so they are NOT square) and bottom-anchor so it sits on the tile.
        // Drawing a non-square sprite into a forced square was stretching entities.
        const w = HEX_R * 1.05 * pop;
        const h = w * (img.naturalHeight / img.naturalWidth);
        const base = HEX_R * 0.30; // ground-contact point, below the tile centre

        ctx.save();
        ctx.translate(screenX, screenY + bob);
        ctx.scale(zoom, zoom);
        ctx.imageSmoothingEnabled = false;

        // Soft ground shadow at the base
        ctx.globalAlpha = 0.28 * e._spawnT;
        ctx.fillStyle = '#000';
        ctx.beginPath();
        ctx.ellipse(0, base, w * 0.34, w * 0.11, 0, 0, Math.PI * 2);
        ctx.fill();

        ctx.globalAlpha = e._spawnT;
        ctx.drawImage(img, -w / 2, base - h, w, h);
        ctx.restore();
    });
}

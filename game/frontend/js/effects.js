import state from './state.js';
import { hexToPixel } from './hex.js';
import { HEX_R } from './config.js';

const activeEffects = [];
const attackedTiles = new Map(); // q,r -> { startTime, attackerId }

export function addAttackIndicator(q, r, attackerId) {
    const key = `${q},${r}`;
    attackedTiles.set(key, {
        startTime: state.time,
        attackerId,
        pulseOffset: Math.random() * Math.PI * 2
    });
}

export function removeAttackIndicator(q, r) {
    attackedTiles.delete(`${q},${r}`);
}

export function clearAttackIndicators() {
    attackedTiles.clear();
}

export function spawnExplosion(x, y, color = '255, 100, 80') {
    const particleCount = 20 + Math.floor(Math.random() * 15);

    for (let i = 0; i < particleCount; i++) {
        const angle = (Math.PI * 2 * i) / particleCount + Math.random() * 0.5;
        const speed = 80 + Math.random() * 120;
        const size = 3 + Math.random() * 6;
        const lifetime = 0.4 + Math.random() * 0.4;

        activeEffects.push({
            type: 'particle',
            x, y,
            vx: Math.cos(angle) * speed,
            vy: Math.sin(angle) * speed,
            size,
            color,
            alpha: 1,
            lifetime,
            maxLifetime: lifetime,
            gravity: 50,
        });
    }

    // Add shockwave ring
    activeEffects.push({
        type: 'shockwave',
        x, y,
        radius: 10,
        maxRadius: 120,
        alpha: 0.8,
        color,
        lifetime: 0.5,
        maxLifetime: 0.5,
    });

    // Add flash
    activeEffects.push({
        type: 'flash',
        x, y,
        radius: 60,
        alpha: 1,
        color,
        lifetime: 0.15,
        maxLifetime: 0.15,
    });
}

export function spawnSmokeTrail(x, y) {
    activeEffects.push({
        type: 'smoke',
        x, y,
        size: 8 + Math.random() * 8,
        alpha: 0.4,
        lifetime: 0.8 + Math.random() * 0.4,
        maxLifetime: 1.2,
        drift: (Math.random() - 0.5) * 20,
    });
}

export function spawnImpactSparks(x, y, color = '255, 200, 100') {
    for (let i = 0; i < 8; i++) {
        const angle = Math.random() * Math.PI * 2;
        const speed = 30 + Math.random() * 60;

        activeEffects.push({
            type: 'spark',
            x, y,
            vx: Math.cos(angle) * speed,
            vy: Math.sin(angle) * speed - 40,
            size: 2 + Math.random() * 2,
            color,
            alpha: 1,
            lifetime: 0.3 + Math.random() * 0.3,
            maxLifetime: 0.6,
            gravity: 200,
        });
    }
}

export function updateEffects(dt) {
    for (let i = activeEffects.length - 1; i >= 0; i--) {
        const e = activeEffects[i];
        e.lifetime -= dt;

        if (e.lifetime <= 0) {
            activeEffects.splice(i, 1);
            continue;
        }

        const progress = 1 - (e.lifetime / e.maxLifetime);

        switch (e.type) {
            case 'particle':
            case 'spark':
                e.x += e.vx * dt;
                e.y += e.vy * dt;
                e.vy += e.gravity * dt;
                e.alpha = 1 - progress;
                e.size *= 0.97;
                break;

            case 'shockwave':
                e.radius = e.maxRadius * progress;
                e.alpha = 0.8 * (1 - progress);
                break;

            case 'flash':
                e.alpha = 1 - progress * progress;
                e.radius = 60 + progress * 40;
                break;

            case 'smoke':
                e.x += e.drift * dt;
                e.y -= 15 * dt;
                e.size += 8 * dt;
                e.alpha = 0.4 * (1 - progress);
                break;
        }
    }
}

export function drawEffects() {
    const { ctx, cameraX, cameraY, zoom, canvas, time } = state;

    // Draw attack indicators on tiles
    ctx.save();
    attackedTiles.forEach((data, key) => {
        const [q, r] = key.split(',').map(Number);
        const pos = hexToPixel(q, r);
        const screenX = (pos.x - cameraX) * zoom + canvas.width / 2;
        const screenY = (pos.y - cameraY) * zoom + canvas.height / 2;

        if (screenX < -150 || screenX > canvas.width + 150 ||
            screenY < -150 || screenY > canvas.height + 150) return;

        const elapsed = (time - data.startTime) * 0.1;
        const pulse = 0.4 + Math.sin(elapsed * 3 + data.pulseOffset) * 0.3;
        const fastPulse = 0.5 + Math.sin(elapsed * 8) * 0.5;

        ctx.save();
        ctx.translate(screenX, screenY);
        ctx.scale(zoom, zoom);

        // Pulsing red danger zone
        const dangerGrad = ctx.createRadialGradient(0, 0, 0, 0, 0, HEX_R * 1.2);
        dangerGrad.addColorStop(0, `rgba(255, 60, 60, ${pulse * 0.4})`);
        dangerGrad.addColorStop(0.5, `rgba(255, 30, 30, ${pulse * 0.2})`);
        dangerGrad.addColorStop(1, 'rgba(255, 0, 0, 0)');
        ctx.fillStyle = dangerGrad;
        ctx.beginPath();
        ctx.arc(0, 0, HEX_R * 1.2, 0, Math.PI * 2);
        ctx.fill();

        // Rotating danger symbols
        ctx.strokeStyle = `rgba(255, 80, 80, ${pulse})`;
        ctx.lineWidth = 2;
        for (let i = 0; i < 3; i++) {
            const angle = elapsed + (i * Math.PI * 2 / 3);
            const dist = HEX_R * 0.6;
            const sx = Math.cos(angle) * dist;
            const sy = Math.sin(angle) * dist;

            ctx.beginPath();
            ctx.arc(sx, sy, 6, 0, Math.PI * 2);
            ctx.stroke();
        }

        // Warning crosshairs
        ctx.strokeStyle = `rgba(255, 100, 100, ${fastPulse * 0.6})`;
        ctx.lineWidth = 1.5;
        const crossSize = HEX_R * 0.4;
        ctx.beginPath();
        ctx.moveTo(-crossSize, 0);
        ctx.lineTo(crossSize, 0);
        ctx.moveTo(0, -crossSize);
        ctx.lineTo(0, crossSize);
        ctx.stroke();

        // Corner brackets
        ctx.strokeStyle = `rgba(255, 50, 50, ${pulse})`;
        ctx.lineWidth = 2;
        const bracketSize = HEX_R * 0.7;
        const bracketLen = 12;

        // Top-left
        ctx.beginPath();
        ctx.moveTo(-bracketSize, -bracketSize + bracketLen);
        ctx.lineTo(-bracketSize, -bracketSize);
        ctx.lineTo(-bracketSize + bracketLen, -bracketSize);
        ctx.stroke();

        // Top-right
        ctx.beginPath();
        ctx.moveTo(bracketSize - bracketLen, -bracketSize);
        ctx.lineTo(bracketSize, -bracketSize);
        ctx.lineTo(bracketSize, -bracketSize + bracketLen);
        ctx.stroke();

        // Bottom-left
        ctx.beginPath();
        ctx.moveTo(-bracketSize, bracketSize - bracketLen);
        ctx.lineTo(-bracketSize, bracketSize);
        ctx.lineTo(-bracketSize + bracketLen, bracketSize);
        ctx.stroke();

        // Bottom-right
        ctx.beginPath();
        ctx.moveTo(bracketSize - bracketLen, bracketSize);
        ctx.lineTo(bracketSize, bracketSize);
        ctx.lineTo(bracketSize, bracketSize - bracketLen);
        ctx.stroke();

        ctx.restore();
    });
    ctx.restore();

    // Draw particle effects
    activeEffects.forEach(e => {
        const screenX = (e.x - cameraX) * zoom + canvas.width / 2;
        const screenY = (e.y - cameraY) * zoom + canvas.height / 2;

        if (screenX < -100 || screenX > canvas.width + 100 ||
            screenY < -100 || screenY > canvas.height + 100) return;

        ctx.save();
        ctx.globalAlpha = e.alpha;

        switch (e.type) {
            case 'particle':
                ctx.fillStyle = `rgb(${e.color})`;
                ctx.beginPath();
                ctx.arc(screenX, screenY, e.size * zoom, 0, Math.PI * 2);
                ctx.fill();
                break;

            case 'spark':
                ctx.fillStyle = `rgb(${e.color})`;
                ctx.shadowColor = `rgb(${e.color})`;
                ctx.shadowBlur = 5;
                ctx.beginPath();
                ctx.arc(screenX, screenY, e.size * zoom, 0, Math.PI * 2);
                ctx.fill();
                break;

            case 'shockwave':
                ctx.strokeStyle = `rgb(${e.color})`;
                ctx.lineWidth = 3 * zoom * (1 - e.lifetime / e.maxLifetime);
                ctx.beginPath();
                ctx.arc(screenX, screenY, e.radius * zoom, 0, Math.PI * 2);
                ctx.stroke();
                break;

            case 'flash':
                const flashGrad = ctx.createRadialGradient(
                    screenX, screenY, 0,
                    screenX, screenY, e.radius * zoom
                );
                flashGrad.addColorStop(0, `rgba(${e.color}, ${e.alpha})`);
                flashGrad.addColorStop(0.3, `rgba(${e.color}, ${e.alpha * 0.5})`);
                flashGrad.addColorStop(1, `rgba(${e.color}, 0)`);
                ctx.fillStyle = flashGrad;
                ctx.beginPath();
                ctx.arc(screenX, screenY, e.radius * zoom, 0, Math.PI * 2);
                ctx.fill();
                break;

            case 'smoke':
                ctx.fillStyle = `rgba(80, 80, 80, ${e.alpha})`;
                ctx.beginPath();
                ctx.arc(screenX, screenY, e.size * zoom, 0, Math.PI * 2);
                ctx.fill();
                break;
        }

        ctx.restore();
    });
}

export function getActiveEffectsCount() {
    return activeEffects.length;
}

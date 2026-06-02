import state from './state.js';

// =============================================================================
// Post-process grade: the cheap "photograph" glue drawn LAST over the map.
//   1) a subtle warm/cool colour-grade tint (drifts on the shared hue clock)
//   2) ~36 drifting dust motes (near-camera parallax) for living-space feel
//   3) a vignette to focus the frame
// All screen-space, no hex math. The HTML command-center panels sit above the
// canvas, so only the game map is graded.
// =============================================================================

const MOTES = Array.from({ length: 36 }, () => ({
  x: Math.random(),
  y: Math.random(),
  z: 0.4 + Math.random() * 0.6,
  r: 1 + Math.floor(Math.random() * 2),
  t: Math.random() * Math.PI * 2,
}));

export function drawPostGrade() {
  const { ctx, canvas, cameraX, cameraY, time } = state;
  if (!ctx) return;
  const W = canvas.width, H = canvas.height;
  const hue = (Math.sin(time * 0.002) + 1) / 2;

  // 1) colour grade — very gentle warm/cool wash (kept low so it doesn't muddy)
  ctx.save();
  ctx.globalCompositeOperation = 'soft-light';
  ctx.fillStyle = `rgba(${Math.round(150 + hue * 80)}, 80, ${Math.round(140 - hue * 30)}, 0.08)`;
  ctx.fillRect(0, 0, W, H);
  ctx.restore();

  // 2) drifting dust motes
  ctx.save();
  ctx.globalCompositeOperation = 'screen';
  for (const m of MOTES) {
    const px = (((m.x * W - cameraX * 0.8 * m.z) % (W + 60)) + W + 60) % (W + 60) - 30;
    const py = (((m.y * H - cameraY * 0.8 * m.z) % (H + 60)) + H + 60) % (H + 60) - 30;
    const tw = 0.3 + Math.sin(time * 0.03 + m.t) * 0.3;
    ctx.fillStyle = `rgba(190, 205, 255, ${tw * 0.5})`;
    ctx.fillRect(px, py, m.r, m.r);
  }
  ctx.restore();

  // 3) vignette
  ctx.save();
  const vig = ctx.createRadialGradient(
    W / 2, H * 0.45, Math.min(W, H) * 0.34,
    W / 2, H * 0.5, Math.max(W, H) * 0.78
  );
  vig.addColorStop(0, 'transparent');
  vig.addColorStop(1, 'rgba(2, 3, 10, 0.55)');
  ctx.fillStyle = vig;
  ctx.fillRect(0, 0, W, H);
  ctx.restore();
}

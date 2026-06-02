/**
 * Retro Diffusion client — on-demand pixel-art sprite generation.
 *
 * Used by the "create entity" flow: an agent (or a dev trigger) supplies a
 * prompt, and we get back a transparent-background PNG to drop onto a tile.
 *
 * Auth: header `X-RD-Token`. Endpoint: POST https://api.retrodiffusion.ai/v1/inferences
 * Response: { base64_images: [<base64 png>], balance_cost, remaining_balance, ... }
 * Key comes from process.env.RETRO_DIFFUSION_API_KEY (see game/server/.env).
 */

const RD_BASE = 'https://api.retrodiffusion.ai/v1';

export interface GenerateOptions {
  width?: number;
  height?: number;
  promptStyle?: string;
  removeBg?: boolean;
  seed?: number;
}

export interface GenerateResult {
  png: Buffer;
  balanceCost?: number;
  remainingBalance?: number;
}

export async function generateSprite(prompt: string, opts: GenerateOptions = {}): Promise<GenerateResult> {
  const key = process.env.RETRO_DIFFUSION_API_KEY;
  if (!key) throw new Error('RETRO_DIFFUSION_API_KEY is not set (see game/server/.env)');

  const body: Record<string, unknown> = {
    prompt,
    prompt_style: opts.promptStyle ?? 'rd_fast__simple',
    width: opts.width ?? 256,
    height: opts.height ?? 256,
    num_images: 1,
    remove_bg: opts.removeBg ?? true,
  };
  if (opts.seed !== undefined) body.seed = opts.seed;

  const res = await fetch(`${RD_BASE}/inferences`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-RD-Token': key },
    body: JSON.stringify(body),
  });

  if (!res.ok) {
    const text = await res.text();
    throw new Error(`Retro Diffusion HTTP ${res.status}: ${text.slice(0, 500)}`);
  }

  const json = (await res.json()) as {
    base64_images?: string[];
    balance_cost?: number;
    remaining_balance?: number;
    detail?: unknown;
  };

  const b64 = json.base64_images?.[0];
  if (!b64) throw new Error(`Retro Diffusion returned no image: ${JSON.stringify(json).slice(0, 300)}`);

  return {
    png: Buffer.from(b64, 'base64'),
    balanceCost: json.balance_cost,
    remainingBalance: json.remaining_balance,
  };
}

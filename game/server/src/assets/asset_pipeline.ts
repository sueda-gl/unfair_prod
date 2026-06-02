/**
 * LOCKED asset pipeline (server bridge).
 *
 * The single source of the visual rules is game/tools/generate_asset.py (PixelEngine,
 * 3/4-iso scaffold per category, NEAREST downscale, magenta-key bg removal, trim).
 * Rather than duplicate that logic in TS, the server shells out to the script so the
 * agent's create-entity produces assets identical to the manual pipeline.
 *
 * Env:
 *   PIXELENGINE_API_KEY  — required to use this path (else callers fall back to RD).
 *   ASSET_GEN_PYTHON     — python with Pillow (default: <repo>/harness/.venv/bin/python).
 */
import { spawn } from 'child_process';
import path from 'path';
import fs from 'fs';
import { fileURLToPath } from 'url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
// src/assets -> ../../../.. = repo root (game/server/src/assets -> game/server/src -> game/server -> game -> repo)
const REPO = path.join(__dirname, '../../../..');
const SCRIPT = path.join(REPO, 'game/tools/generate_asset.py');

export function pixelEngineEnabled(): boolean {
  return !!process.env.PIXELENGINE_API_KEY && fs.existsSync(SCRIPT);
}

export type AssetCategory = 'building' | 'creature' | 'flat' | 'prop' | 'tile';

/**
 * Generate an asset via the locked pipeline and write it to `outFile`.
 * Throws on any failure (caller should fall back to Retro Diffusion).
 */
export async function generateViaPipeline(opts: {
  category: AssetCategory;
  prompt: string;        // subject (+ motif); the script adds the scaffold + bg
  ref?: string;          // forge|spire|keep|lab|reactor|... | fox | none
  grid?: number;
  outFile: string;
}): Promise<void> {
  const key = process.env.PIXELENGINE_API_KEY;
  if (!key) throw new Error('PIXELENGINE_API_KEY not set');
  const py = process.env.ASSET_GEN_PYTHON || path.join(REPO, 'harness/.venv/bin/python');

  const args = [SCRIPT, '--type', opts.category, '--prompt', opts.prompt, '--out', opts.outFile];
  if (opts.ref) args.push('--ref', opts.ref);
  if (opts.grid) args.push('--grid', String(opts.grid));

  await new Promise<void>((resolve, reject) => {
    const ch = spawn(py, args, { env: { ...process.env, PE_KEY: key } });
    let err = '';
    ch.stderr.on('data', (d) => { err += d.toString(); });
    ch.on('error', reject);
    ch.on('close', (code) => {
      if (code === 0 && fs.existsSync(opts.outFile)) resolve();
      else reject(new Error(`generate_asset.py exit ${code}: ${err.slice(0, 400)}`));
    });
  });
}

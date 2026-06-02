/**
 * Sprite generation helper — shared by the dev route and the authed creation
 * action so both go through one pipeline. Tries the locked PixelEngine pipeline
 * first (category-aware), falls back to Retro Diffusion.
 *
 * Extracted from routes/dev.ts so game/creation.ts can reuse it without a
 * route↔game import cycle.
 */
import { v4 as uuidv4 } from 'uuid';
import path from 'path';
import fs from 'fs';
import { fileURLToPath } from 'url';
import { generateSprite } from './retro_diffusion.js';
import { generateViaPipeline, pixelEngineEnabled, AssetCategory } from './asset_pipeline.js';
import { RD_PROMPT_STYLE, RD_SIZE } from '../game/domains.js';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
// src/assets -> ../../../generated = game/ ; served by express.static(game/) at /generated/<file>.
const GENERATED_DIR = path.join(__dirname, '../../../generated');

export async function generateAndSave(prompt: string): Promise<{ sprite_url: string; balanceCost?: number; remainingBalance?: number }> {
  const result = await generateSprite(prompt, {
    width: RD_SIZE, height: RD_SIZE, promptStyle: RD_PROMPT_STYLE, removeBg: true,
  });
  fs.mkdirSync(GENERATED_DIR, { recursive: true });
  const file = `entity_${uuidv4()}.png`;
  fs.writeFileSync(path.join(GENERATED_DIR, file), result.png);
  return { sprite_url: `/generated/${file}`, balanceCost: result.balanceCost, remainingBalance: result.remainingBalance };
}

/**
 * Generate an entity sprite via the LOCKED PixelEngine pipeline (category-aware:
 * buildings vs creatures get different scaffolds/refs/grids). Falls back to
 * Retro Diffusion if PixelEngine isn't configured or the pipeline errors.
 */
export async function generateAsset(
  category: AssetCategory, pipelinePrompt: string, ref: string, rdPrompt: string
): Promise<{ sprite_url: string; balanceCost?: number; remainingBalance?: number }> {
  if (pixelEngineEnabled()) {
    try {
      fs.mkdirSync(GENERATED_DIR, { recursive: true });
      const file = `entity_${uuidv4()}.png`;
      await generateViaPipeline({ category, prompt: pipelinePrompt, ref, outFile: path.join(GENERATED_DIR, file) });
      return { sprite_url: `/generated/${file}` };
    } catch (e) {
      console.warn('[asset] PixelEngine pipeline failed -> RD fallback:', String(e).slice(0, 200));
    }
  }
  return generateAndSave(rdPrompt);
}

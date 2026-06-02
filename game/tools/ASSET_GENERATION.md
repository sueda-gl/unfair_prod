# Station Zero — Asset Generation Rules (LOCKED)

How every game asset (buildings, ponds, tile undersides, etc.) is made so it stays
consistent with the map. Enforced by `generate_asset.py`; finishing pass in `pixelate.py`.

## Tooling
- **PixelEngine** — `POST https://api.pixelengine.ai/functions/v1/generate-image`
  (Bearer `PE_KEY`), async: returns `api_job_id` → poll `GET /jobs?id=` → `output.url`.
  - Model **`nb_pro`** = best (36 cr). `nb_flash` = cheaper fallback (12 cr).
  - `pixel_config: { colors: 16 }` is **required**. No width/height params (model-fixed).
- **Retro Diffusion** (`api.retrodiffusion.ai`, `X-RD-Token`) = secondary fallback.
- Pillow runs in `harness/.venv` (system python lacks wheels).

## The 6 locked rules

1. **The image reference is the master control.** PixelEngine is image-to-image; the
   reference transfers **perspective + pixel-pitch + palette** at once.
   - New building → reference an **existing on-map building** (`forge`/`spire`).
   - Match a user's look (pond, vibrant tiles) → feed the **user's reference image**.
   - The fox is *only* a perspective hint and lets ornate subjects drift top-down —
     prefer an existing building.

2. **Perspective = 3/4 isometric.** Rotate so a vertical **corner** faces the viewer and
   **two faces** show (front + one side) → real depth, slight high angle. A dead-on front
   view reads as a flat sticker "plastered" on the top-down hex map. (This was *the* fix.)

3. **Pixellation = NEAREST, never LANCZOS.** Generate big, then **NEAREST**-downscale to a
   small grid. LANCZOS averages → dims/muds the blocks (it ruined the forge once). NEAREST
   keeps blocks hard & bright. Match the map pitch — the **forge is the gold standard**.
   - Don't re-chunk an already-clean simple sprite (re-sampling muds it).
   - Typical downscale width: buildings ~64–110, tile-bases ~120–140, pools ~80–90.

4. **Background removal = magenta key + corner flood-fill.** Prompt a *solid magenta*
   background; flood-fill from the 4 corners within a tolerance → alpha 0. Magenta is far
   from subject colors, so it keys cleanly (vs eating dark/earthy parts).

5. **Trim to flush.** Vertical-trim transparent padding (keep width) so the sprite's base =
   its content bottom → it sits flush on the tile, not floating. Flat elements (water) get a
   full bbox crop and are centred.

6. **Grounding on the map** (in `frontend/js/structures.js`):
   - **Pixelated contact shadow** seated at the sprite's *real visual base* (`baseFrac`
     scans the alpha profile, since isometric sprites taper to a tip). Shadow is rendered
     low-res + NEAREST-upscaled so its edge is chunky (a clean AA ellipse looks wrong).
   - **Glow halos only on light-emitters** (forge/reactor/lab); a glow around a plain
     building makes it look like it's floating. Emitters also puff rising particles.
   - Flat elements (water) draw first/under, centred, no shadow.

## Pipeline (what `generate_asset.py` does)
`prompt + reference → PixelEngine nb_pro → poll → flood-fill magenta bg → NEAREST downscale → trim → save`

```
PE_KEY=... python3 generate_asset.py \
  --type building --ref forge --grid 72 \
  --prompt "a whimsical SPACE GUILD TOWER with stacked floors, a balcony and a banner" \
  --out ../frontend/assets/island3/bld_guild.png
```
- `--type building` prepends the **3/4-iso** scaffold; `--type flat` the flat-element scaffold.
- `--ref forge|spire|keep|lab|market` references a finished building; or pass an image path
  to match a user's reference; or `none`/`fox`.
- `pixelate.py <in> <out> <grid>` is the standalone NEAREST chunk+trim finishing pass.

## Map integration (where assets are wired)
- Standing buildings: `STRUCT` registry + `LAYOUT`/`COMPOSITION`/`FREE` in `structures.js`.
- Per-civ tile look: special-cased sprite fn in `map.js` (e.g. `aureliaSprite`, `everbloomSprite`).
- Tile undersides: `drawTileBases()`; pools: `drawEverbloomPools()` / flat placements.
- A new civ/island is seeded with a `scripts/seed-<name>.ts` (claims tiles for an owner_id).

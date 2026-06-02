#!/usr/bin/env python3
"""
Station Zero — LOCKED asset-generation pipeline.

This encodes the rules we converged on for generating game assets (the buildings,
the pond, the tile undersides, etc.) so every new asset comes out consistent with
the map. See ASSET_GENERATION.md for the human-readable spec.

THE RULES (enforced below):
  1. Tool: PixelEngine (api.pixelengine.ai), model nb_pro (best) — async:
     POST /generate-image -> api_job_id -> poll GET /jobs?id= -> output.url.
     pixel_config {colors:N} REQUIRED. nb_flash (cheaper) as a fallback.
  2. The IMAGE REFERENCE is the master control. Feeding an image (img2img)
     transfers PERSPECTIVE + PIXEL-PITCH + PALETTE all at once:
       --ref forge / spire  -> a NEW building inherits the map's look.
       --ref <path>         -> match a user-supplied reference (pond, tiles...).
       --ref fox            -> only the fox's perspective (use for the very first
                               building of a new style; ornate subjects drift to
                               top-down, so prefer an existing building instead).
  3. PERSPECTIVE for buildings = 3/4 ISOMETRIC: rotate so a vertical CORNER faces
     the viewer and TWO faces show (front + one side) for real depth, at a slight
     high angle. A dead-on front view looks "plastered" on the top-down hex map.
  4. PIXELLATION: generate big, then NEAREST-downscale to a small grid. NEVER
     LANCZOS (it averages -> dims/muds the blocks). NEAREST keeps blocks hard.
     Match the map pitch (the forge is the gold standard).
  5. BACKGROUND removal: prompt a SOLID MAGENTA bg, flood-fill from the corners
     -> alpha 0 (magenta is far from subject colors, so it keys cleanly).
  6. TRIM: vertical-trim transparent padding (keep width) so the sprite base is
     flush and sits on the tile (no floating). Flat elements (water) full-crop.

Usage:
  generate_asset.py --type building --ref forge \
      --prompt "a whimsical SPACE GUILD TOWER with stacked floors and a banner" \
      --out ../frontend/assets/island3/bld_guild.png --grid 72

  generate_asset.py --type flat --ref /path/to/pond_reference.png \
      --prompt "a small irregular pond with a dark rim and ripples" \
      --out ../frontend/assets/island3/bld_pond.png --grid 88

Env: PE_KEY (PixelEngine key). Requires Pillow in the harness venv.
"""
import os, sys, json, time, base64, io, argparse, urllib.request, urllib.error
from collections import deque
from pathlib import Path
from PIL import Image

PEB = "https://api.pixelengine.ai/functions/v1"
ROOT = Path(__file__).resolve().parents[1]            # game/
ASSETS = ROOT / "frontend" / "assets" / "island3"
TILES = ROOT / "frontend" / "tiles"
FOX = ROOT / "frontend" / "tiles" / "Starting-from-the-front-facing-pose,-the-orange-fox-in-the-b.png"

# 3/4-isometric perspective scaffold for standing buildings (rule 3).
ISO_SCAFFOLD = (
    "Render in a 3/4 ISOMETRIC three-quarter view: rotate the building so a vertical "
    "CORNER faces the viewer and you clearly see TWO sides at once (the front and one "
    "side wall), giving real 3D depth and volume, seen from a slight high angle like an "
    "isometric game building — NOT a flat straight-on front view. Bold CHUNKY low-resolution "
    "PIXEL ART with big visible pixels, a limited palette, clean 16-bit retro game style. ")
CREATURE_SCAFFOLD = (
    "Render as a single small CUTE CREATURE game sprite in a front three-quarter view (a "
    "little character standing on the ground), bold CHUNKY low-resolution PIXEL ART with big "
    "visible pixels, a limited palette, clean 16-bit retro game style. ")
FLAT_SCAFFOLD = (
    "Render as a flat top-down 3/4 element lying on the ground, chunky low-resolution pixel "
    "art with big visible pixels, a limited palette. ")
PROP_SCAFFOLD = (
    "Render as a single small standalone PROP / OBJECT in a 3/4 view, bold CHUNKY "
    "low-resolution PIXEL ART with big visible pixels, a limited palette, clean. ")
TILE_SCAFFOLD = (
    "Render as a single hexagonal game TILE seen from a slight high top-down angle, bold "
    "CHUNKY low-resolution PIXEL ART, big visible pixels, a limited palette. ")
BG = "Isolated sprite on a plain SOLID MAGENTA background, no scenery, no ground, no border."

# Per-category generation config — the single source of per-type rules.
#   scaffold : perspective/style wording prepended to the subject
#   grid     : NEAREST downscale width (px)
#   ref      : default img2img reference ("forge"/"spire"/... | "fox" | "none")
#   trim     : "vertical" (keep width) | "full" (bbox crop) | "none"
CATEGORIES = {
    "building": {"scaffold": ISO_SCAFFOLD,    "grid": 72,  "ref": "forge", "trim": "vertical"},
    "creature": {"scaffold": CREATURE_SCAFFOLD, "grid": 60, "ref": "fox",   "trim": "vertical"},
    "flat":     {"scaffold": FLAT_SCAFFOLD,    "grid": 88,  "ref": "none",  "trim": "full"},
    "prop":     {"scaffold": PROP_SCAFFOLD,    "grid": 56,  "ref": "none",  "trim": "vertical"},
    "tile":     {"scaffold": TILE_SCAFFOLD,    "grid": 130, "ref": "none",  "trim": "none"},
}
KNOWN_BUILDINGS = {"forge", "spire", "keep", "lab", "reactor", "grove", "market"}


def pe_call(method, path, key, body=None, timeout=60):
    r = urllib.request.Request(PEB + path, data=(json.dumps(body).encode() if body else None), method=method)
    r.add_header("Authorization", "Bearer " + key)
    if body:
        r.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(r, timeout=timeout) as resp:
        return json.loads(resp.read())


def load_reference(ref):
    """Return a base64 data-URL for the img2img reference, or None."""
    if not ref:
        return None
    if ref == "castle" or ref in KNOWN_BUILDINGS:
        p = ASSETS / ("pe_test_castle.png" if ref == "castle" else f"bld_{ref}.png")
        im = Image.open(p).convert("RGBA")
        big = im.resize((im.width * 5, im.height * 5), Image.NEAREST)   # upscale so it reads as a clear ref
        bg = Image.new("RGBA", big.size, (18, 18, 26, 255)); bg.alpha_composite(big)
        im = bg.convert("RGB")
    elif ref == "fox":
        strip = Image.open(FOX).convert("RGBA"); fw = strip.width // 16
        im = strip.crop((5 * fw, 0, 6 * fw, strip.height)).resize((fw * 4, strip.height * 4), Image.NEAREST).convert("RGB")
    else:
        im = Image.open(ref).convert("RGB"); im.thumbnail((512, 512))
    b = io.BytesIO(); im.save(b, "PNG")
    return "data:image/png;base64," + base64.b64encode(b.getvalue()).decode()


def cutbg(im, tol=60):
    """Flood-fill the background from the 4 corners -> transparent (rule 5)."""
    im = im.convert("RGBA"); px = im.load(); W, H = im.size; bg = px[0, 0][:3]
    seen = set(); dq = deque([(0, 0), (W - 1, 0), (0, H - 1), (W - 1, H - 1)])
    for c in dq:
        seen.add(c)
    while dq:
        x, y = dq.popleft(); r, g, b, a = px[x, y]
        if abs(r - bg[0]) + abs(g - bg[1]) + abs(b - bg[2]) > tol:
            continue
        px[x, y] = (r, g, b, 0)
        for nx, ny in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
            if 0 <= nx < W and 0 <= ny < H and (nx, ny) not in seen:
                seen.add((nx, ny)); dq.append((nx, ny))
    return im


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--type", choices=list(CATEGORIES), default="building")
    ap.add_argument("--prompt", required=True, help="the subject, e.g. 'a whimsical SPACE GUILD TOWER ...'")
    ap.add_argument("--ref", default="", help="forge|spire|keep|lab|reactor|grove|market|fox|<image path>|none (default = category's ref)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--grid", type=int, default=0, help="NEAREST downscale width (px); 0 = default for type")
    ap.add_argument("--colors", type=int, default=16)
    ap.add_argument("--model", default="nb_pro")
    ap.add_argument("--no-trim", action="store_true")
    a = ap.parse_args()

    key = os.environ.get("PE_KEY")
    if not key:
        sys.exit("set PE_KEY env var (PixelEngine key)")
    cat = CATEGORIES[a.type]
    grid = a.grid or cat["grid"]
    ref_name = a.ref or cat["ref"]
    ref = None if ref_name in ("none", "") else ref_name
    trim_mode = cat["trim"]
    prompt = f"{a.prompt.strip()}. {cat['scaffold']}{BG}"

    body = {"prompt": prompt, "model": a.model, "pixel_config": {"colors": a.colors}}
    img = load_reference(ref)
    if img:
        body["image"] = img

    print(f"[generate] type={a.type} ref={ref} grid={grid} model={a.model}")
    try:
        jid = pe_call("POST", "/generate-image", key, body).get("api_job_id")
    except urllib.error.HTTPError as e:
        sys.exit(f"submit failed: HTTP {e.code} {e.read().decode()[:200]}")
    print("  job", jid)

    url = None; t0 = time.time()
    while time.time() - t0 < 240:
        time.sleep(4)
        jj = pe_call("GET", f"/jobs?id={jid}", key)
        o = jj.get("output") or {}
        if o.get("url"):
            url = o["url"]; break
        if jj.get("status") in ("failed", "error") or jj.get("error"):
            sys.exit(f"generation failed: {jj}")
    if not url:
        sys.exit("timed out")

    raw = urllib.request.urlopen(url, timeout=60).read()
    im = cutbg(Image.open(io.BytesIO(raw)))
    # downscale: NEAREST only (rule 4)
    im = im.resize((grid, round(im.height * grid / im.width)), Image.NEAREST)
    # trim (rule 6)
    if not a.no_trim and trim_mode != "none":
        bbox = im.split()[3].getbbox()
        if bbox:
            if trim_mode == "full":
                im = im.crop(bbox)                       # centred flat element
            else:
                im = im.crop((0, bbox[1], im.width, bbox[3]))  # vertical trim (keep width)
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    im.save(out)
    print(f"  saved {out} {im.size}")


if __name__ == "__main__":
    main()

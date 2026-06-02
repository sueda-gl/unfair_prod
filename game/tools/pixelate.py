#!/usr/bin/env python3
"""
Standard finishing pass for ALL generated game assets (PixelEngine / Retro
Diffusion). Re-pixelates a sprite down to a chunky native grid so its on-screen
pixel pitch matches the Station Zero map tiles (otherwise hi-res sprites read as
"wrong" — too fine — on the chunky hex map).

Pipeline: NEAREST downscale to a small native width G  ->  quantize to N colors
->  hard alpha threshold (crisp transparent edges). Keep the result SMALL; the
renderer upscales it with image-rendering:pixelated, so the G pixels become big
blocks. NEAREST (not LANCZOS!) is deliberate: averaging filters dim/mud the
blocks. NEAREST keeps them hard and bright. Generate big, then NEAREST-shrink.

Recommended grids (width, px), matched to the map pitch:
    big keep/palace .... 36      mid building (reactor/lab/forge) .... 32
    castle/tower ....... 34      spire/slim ......................... 30
    small prop/creature  24-28   tiny prop .......................... 20

Usage:
    pixelate.py <in.png> <out.png> [grid=34] [colors=16]
Import:
    from pixelate import chunk;  chunk("in.png", 34).save("out.png")
"""
import sys
from PIL import Image


def chunk(src, G=34, colors=16, trim=True):
    im = Image.open(src).convert("RGBA")
    w, h = im.size
    nh = max(1, round(h * G / w))
    sm = im.resize((G, nh), Image.NEAREST)   # NEAREST keeps blocks crisp (no dimming)
    r, g, b, a = sm.split()
    rgb = Image.merge("RGB", (r, g, b)).quantize(colors=colors, method=Image.MEDIANCUT).convert("RGB")
    a = a.point(lambda v: 255 if v > 120 else 0)
    out = Image.merge("RGBA", (*rgb.split(), a))
    # Vertical trim (keep full width): removes transparent top/bottom padding so a
    # bottom-anchored sprite sits flush on its tile instead of floating. Width is
    # preserved so the renderer's width-based sizing + horizontal centering hold.
    if trim:
        bbox = out.split()[3].getbbox()
        if bbox:
            out = out.crop((0, bbox[1], out.width, bbox[3]))
    return out


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(1)
    src, out = sys.argv[1], sys.argv[2]
    G = int(sys.argv[3]) if len(sys.argv) > 3 else 34
    colors = int(sys.argv[4]) if len(sys.argv) > 4 else 16
    chunk(src, G, colors).save(out)
    print(f"pixelated {src} -> {out} (grid {G}, {colors} colors)")

#!/usr/bin/env python3
"""make_icon.py -- regenerate assets/stacks.ico (+ a 256 px PNG preview) from the
geometry in assets/stacks-icon.svg.

Pillow can't render SVG, so the same shapes are drawn here directly: each size is
rendered at 8x and downsampled, and the small sizes (16-32 px) get bolder strokes and
a filled play triangle so the glyph stays readable instead of turning into grey mush.

The .ico is committed, so building the installer never needs Pillow. Re-run this only
after changing the icon (and then update assets/stacks-icon.svg + web/favicon.svg too).

Run inside WSL with the pipeline venv (it has Pillow):
    python tools/make_icon.py
"""
from pathlib import Path

from PIL import Image, ImageDraw

ROOT   = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"

BG     = (0, 0, 0, 255)
PURPLE = (0xC4, 0x62, 0xDD, 255)
SIZES  = [16, 24, 32, 48, 64, 128, 256]
SS     = 8                      # supersampling factor

# Geometry in the SVG's 256-unit space.
RADIUS   = 28
TRIANGLE = [(60, 98), (60, 162), (112, 130)]
TRI_W    = 13
LINES    = [((120, 84), (198, 84)), ((135, 113), (198, 113)),
            ((135, 143), (198, 143)), ((120, 172), (198, 172))]
LINE_W   = 10


def _round_line(d, p0, p1, w, fill):
    d.line([p0, p1], fill=fill, width=round(w))
    r = w / 2
    for x, y in (p0, p1):
        d.ellipse([x - r, y - r, x + r, y + r], fill=fill)


def render(size: int) -> Image.Image:
    px = size * SS
    k  = px / 256
    # Small sizes: thicker strokes, solid triangle (a 1 px outline disappears).
    small = size <= 32
    boost = {16: 1.6, 24: 1.4, 32: 1.2}.get(size, 1.0)

    img = Image.new("RGBA", (px, px), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, px - 1, px - 1], radius=RADIUS * k, fill=BG)

    tri = [(x * k, y * k) for x, y in TRIANGLE]
    tw  = TRI_W * k * boost
    if small:
        d.polygon(tri, fill=PURPLE)
    for i in range(3):
        _round_line(d, tri[i], tri[(i + 1) % 3], tw, PURPLE)

    lw = LINE_W * k * boost
    for (x0, y0), (x1, y1) in LINES:
        _round_line(d, (x0 * k, y0 * k), (x1 * k, y1 * k), lw, PURPLE)

    return img.resize((size, size), Image.LANCZOS)


def main():
    ASSETS.mkdir(exist_ok=True)
    frames = [render(s) for s in SIZES]
    big = frames[-1]
    big.save(ASSETS / "stacks.ico", format="ICO",
             sizes=[(s, s) for s in SIZES], append_images=frames[:-1])
    big.save(ASSETS / "stacks-icon-256.png")
    # Contact sheet of every frame at 1:1 (on grey), to eyeball the small sizes.
    # Goes to tmp/ (gitignored) -- it's a check, not an asset.
    sheet = Image.new("RGBA", (sum(SIZES) + 10 * (len(SIZES) + 1), 256 + 20), (128, 128, 128, 255))
    x = 10
    for s, f in zip(SIZES, frames):
        sheet.alpha_composite(f, (x, 10))
        x += s + 10
    (ROOT / "tmp").mkdir(exist_ok=True)
    sheet.save(ROOT / "tmp" / "stacks-icon-sizes.png")
    print(f"wrote {ASSETS / 'stacks.ico'} ({', '.join(map(str, SIZES))} px); "
          f"size check: {ROOT / 'tmp' / 'stacks-icon-sizes.png'}")


if __name__ == "__main__":
    main()

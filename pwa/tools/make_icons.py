# SPDX-License-Identifier: Apache-2.0
"""Generate the AgroDuet app icons (SVG + PNG 192/512 + maskable 512) from one geometry.

The icon shows the "duet" of the product: a wheat ear (crop / disease) and a water drop
(drought) on the brand green. Pure Pillow drawing (4x supersampling), no external assets.

Usage (from prototype/):  .venv/Scripts/python.exe pwa/tools/make_icons.py
"""
from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageDraw

ICON_DIR = Path(__file__).resolve().parent.parent / "icons"
BG = "#1f5f3a"
GRAIN = "#f2c14e"
DROP = "#8fd3ff"
HIGHLIGHT = "#ffffff"
SIZE = 512  # design grid

# Wheat ear: stem (cubic Bezier) and grains (centre x, centre y, rotation deg, rx, ry)
STEM = ((186.0, 440.0), (196.0, 330.0), (214.0, 220.0), (232.0, 104.0))
GRAINS = [
    (232.0, 92.0, 8.0, 21.0, 40.0),
    (196.0, 160.0, -32.0, 21.0, 40.0), (258.0, 168.0, 34.0, 21.0, 40.0),
    (186.0, 226.0, -32.0, 21.0, 40.0), (248.0, 234.0, 34.0, 21.0, 40.0),
    (178.0, 292.0, -32.0, 21.0, 40.0), (240.0, 300.0, 34.0, 21.0, 40.0),
]
# Water drop: tip and circular bottom
DROP_TIP = (362.0, 176.0)
DROP_CENTRE = (362.0, 322.0)
DROP_R = 74.0


def _bezier(p: tuple[tuple[float, float], ...], n: int = 64) -> list[tuple[float, float]]:
    """Sample a cubic Bezier curve."""
    (x0, y0), (x1, y1), (x2, y2), (x3, y3) = p
    pts = []
    for i in range(n + 1):
        t = i / n
        a, b, c, d = (1 - t) ** 3, 3 * (1 - t) ** 2 * t, 3 * (1 - t) * t ** 2, t ** 3
        pts.append((a * x0 + b * x1 + c * x2 + d * x3, a * y0 + b * y1 + c * y2 + d * y3))
    return pts


def _ellipse(cx: float, cy: float, rot_deg: float, rx: float, ry: float, n: int = 72) -> list[tuple[float, float]]:
    """Polygon of a rotated ellipse."""
    th = math.radians(rot_deg)
    pts = []
    for i in range(n):
        t = 2 * math.pi * i / n
        x, y = rx * math.cos(t), ry * math.sin(t)
        pts.append((cx + x * math.cos(th) - y * math.sin(th), cy + x * math.sin(th) + y * math.cos(th)))
    return pts


def _drop(n: int = 96) -> list[tuple[float, float]]:
    """Polygon of the water drop: two tangent lines from the tip to the circle plus the lower arc."""
    tx, ty = DROP_TIP
    cx, cy = DROP_CENTRE
    d = math.hypot(cx - tx, cy - ty)
    half = math.asin(DROP_R / d)                       # half opening angle at the tip
    base = math.atan2(cy - ty, cx - tx)                 # direction tip -> centre
    pts = [(tx, ty)]
    # Tangent points (angle on the circle, measured at the centre): the radius is perpendicular
    # to the tangent lines, whose directions are base +/- half. The arc runs around the bottom.
    start = base - half - math.pi / 2
    end = base + half + math.pi / 2
    for i in range(n + 1):
        a = start + (end - start) * i / n
        pts.append((cx + DROP_R * math.cos(a), cy + DROP_R * math.sin(a)))
    return pts


def _transform(pts, scale: float, inset: float):
    return [(inset + x * scale, inset + y * scale) for x, y in pts]


def render_png(size: int, maskable: bool = False) -> Image.Image:
    """Render the icon as RGBA PNG of `size` px (maskable: full-bleed, content in the 80 % safe zone)."""
    ss = 4
    big = size * ss
    img = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    if maskable:
        draw.rectangle((0, 0, big, big), fill=BG)
        scale, inset = big / SIZE * 0.8, big * 0.1
    else:
        draw.rounded_rectangle((0, 0, big - 1, big - 1), radius=int(96 / SIZE * big), fill=BG)
        scale, inset = big / SIZE, 0.0
    # Stem as a chain of discs: a smooth thick curve without segment joints.
    r = 8 * scale
    for x, y in _transform(_bezier(STEM, 400), scale, inset):
        draw.ellipse((x - r, y - r, x + r, y + r), fill=GRAIN)
    for g in GRAINS:
        draw.polygon(_transform(_ellipse(*g), scale, inset), fill=GRAIN)
    draw.polygon(_transform(_drop(), scale, inset), fill=DROP)
    hl = _transform(_ellipse(330.0, 330.0, -20.0, 12.0, 30.0), scale, inset)
    draw.polygon(hl, fill=HIGHLIGHT)
    return img.resize((size, size), Image.Resampling.LANCZOS)


def render_svg() -> str:
    """Same geometry as SVG (used as favicon / header logo)."""
    def path(pts):
        return "M" + " L".join(f"{x:.1f} {y:.1f}" for x, y in pts) + " Z"

    stem = _bezier(STEM, 24)
    stem_d = "M" + " L".join(f"{x:.1f} {y:.1f}" for x, y in stem)
    parts = [
        "<!-- SPDX-License-Identifier: Apache-2.0 -->",
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512" role="img" aria-label="AgroDuet">',
        f'<rect width="512" height="512" rx="96" fill="{BG}"/>',
        f'<path d="{stem_d}" fill="none" stroke="{GRAIN}" stroke-width="16" stroke-linecap="round"/>',
    ]
    for g in GRAINS:
        parts.append(f'<path d="{path(_ellipse(*g, n=36))}" fill="{GRAIN}"/>')
    parts.append(f'<path d="{path(_drop(48))}" fill="{DROP}"/>')
    parts.append(f'<path d="{path(_ellipse(330.0, 330.0, -20.0, 12.0, 30.0, n=24))}" fill="{HIGHLIGHT}"/>')
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def save_png(img: Image.Image, path: Path) -> None:
    """Save as palette PNG: flat artwork (5 colours + anti-aliasing) needs no true colour,
    which keeps the precached app shell small (frugality budget)."""
    quantized = img.quantize(colors=64, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.NONE)
    quantized.save(path, optimize=True)


def main() -> None:
    """Write all icon files into pwa/icons/."""
    ICON_DIR.mkdir(parents=True, exist_ok=True)
    save_png(render_png(192), ICON_DIR / "icon-192.png")
    save_png(render_png(512), ICON_DIR / "icon-512.png")
    save_png(render_png(512, maskable=True), ICON_DIR / "icon-maskable-512.png")
    (ICON_DIR / "icon.svg").write_text(render_svg(), encoding="utf-8")
    for p in sorted(ICON_DIR.iterdir()):
        print(f"{p.name}: {p.stat().st_size} bytes")


if __name__ == "__main__":
    main()

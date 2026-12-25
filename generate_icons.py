#!/usr/bin/env python3
"""Generate PWA icons (icon-192.png, icon-512.png) from code.

Icons are generated instead of committed as binaries, so a fresh clone
gets them by running this script (run.sh does it automatically).
Uses Pillow, which is already in requirements.txt.
"""
import os

from PIL import Image, ImageDraw, ImageFont

MAROON = (92, 18, 24)
GOLD = (212, 160, 32)
CREAM = (255, 244, 214)

OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "icons")


def _font(size):
    for path in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ):
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def make_icon(px):
    img = Image.new("RGB", (px, px), MAROON)
    d = ImageDraw.Draw(img)
    pad = px // 16
    d.rounded_rectangle([pad, pad, px - pad, px - pad], radius=px // 8,
                        outline=GOLD, width=max(2, px // 64))
    font = _font(int(px * 0.42))
    d.text((px / 2, px / 2), "SV", font=font, fill=CREAM, anchor="mm")
    return img


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    for px in (192, 512):
        path = os.path.join(OUT_DIR, f"icon-{px}.png")
        make_icon(px).save(path, "PNG")
        print(f"wrote {path}")


if __name__ == "__main__":
    main()

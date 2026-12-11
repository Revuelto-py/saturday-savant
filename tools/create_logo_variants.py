# This script lives one directory below the repo root; ROOT points back at it so
# .env, the model artifacts and the shared modules resolve the same as before.
import os as _os, sys as _sys
ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if ROOT not in _sys.path:
    _sys.path.insert(0, ROOT)
from PIL import Image, ImageDraw
import os

# Source: static/logo.png, the brand mark (the S with football laces) in WHITE on
# a transparent ground. Every raster below is cut from it. static/favicon.svg is
# the same mark traced to five polygons (cv2 findContours + approxPolyDP, IoU
# 0.99 against this file); redraw it if the mark changes.
STATIC = os.path.join(ROOT, 'static')
mark = Image.open(os.path.join(STATIC, 'logo.png')).convert('RGBA')
mark = mark.crop(mark.getbbox())

BLACK = (0, 0, 0, 255)  # the site's ground (--bg-base, theme-color)
SS = 8                  # supersample factor for the tile's rounded corners


def tile(size, bg=None, pad_pct=0.0, radius_pct=0.0):
    """The mark centred in a size x size square, `pad_pct` of the side clear on
    the long axis. bg=None leaves the square transparent; with a bg the square
    is filled, corners rounded by `radius_pct` (drawn at SS x and shrunk so the
    curve is anti-aliased). The mark is shrunk straight from the source to its
    final size: thumbnail() never upscales, so it can't go through a big canvas."""
    canvas = Image.new('RGBA', (size, size), (0, 0, 0, 0))
    if bg:
        big = Image.new('RGBA', (size * SS, size * SS), (0, 0, 0, 0))
        ImageDraw.Draw(big).rounded_rectangle(
            (0, 0, size * SS - 1, size * SS - 1), radius=round(size * SS * radius_pct), fill=bg)
        canvas = big.resize((size, size), Image.LANCZOS)
    inner = round(size * (1 - 2 * pad_pct))
    m = mark.copy()
    m.thumbnail((inner, inner), Image.LANCZOS)
    canvas.alpha_composite(m, ((size - m.width) // 2, (size - m.height) // 2))
    return canvas


def save(img, name, note):
    img.save(os.path.join(STATIC, name))
    print(f'Saved {name} {img.size} - {note}')


# Navbar, 404 and 500: the bare white mark, tight-cropped, on the site's own
# dark ground. 128 tall is 4x the 32px desktop navbar height.
nav = mark.copy()
nav.thumbnail((128, 128), Image.LANCZOS)
save(nav, 'logo-128.png', 'white mark, transparent')

# Compare share cards (lib/compare_card.py) resize this to a square and lay it
# on their near-black card, so it stays a transparent square.
save(tile(256, pad_pct=0.04), 'logo-mark-256.png', 'white mark, transparent square')

# Everything below lands on surfaces we do not control (link previews, Google,
# iOS home screens, Safari tabs), some of them white, where a white mark on
# transparency would vanish. So these carry the black ground with them.
save(tile(512, BLACK, pad_pct=0.16).convert('RGB'), 'logo-512.png',
     'og:image / JSON-LD logo, mark on black')
# iOS ignores alpha and composites onto black anyway; no rounding (iOS masks it).
save(tile(180, BLACK, pad_pct=0.14).convert('RGB'), 'logo-mark-180.png',
     'apple-touch-icon, mark on black')

# favicon.ico: the fallback for browsers without SVG favicons (Safari) and the
# root path crawlers probe. Chrome, Firefox and Edge take favicon.svg instead,
# which drops the tile and flips black/white with the browser's colour scheme.
# Each frame is drawn at its own size so 16px stays as crisp as it can.
ico = [tile(s, BLACK, pad_pct=0.12, radius_pct=0.22) for s in (16, 32, 48)]
ico[-1].save(os.path.join(STATIC, 'favicon.ico'), format='ICO',
             sizes=[(16, 16), (32, 32), (48, 48)], append_images=ico[:-1])
print('Saved favicon.ico (16/32/48) - mark on a rounded black tile')

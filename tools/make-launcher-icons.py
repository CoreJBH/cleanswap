#!/usr/bin/env python3
"""Builds every launcher and brand asset from the approved TransAct artwork.

Input : transact-icon-1.png (1254x1254, deep-black field, tesseract wireframe
        around a central emerald/gold swap arrow pair)
Output: android/app/src/main/res/mipmap-*/ic_launcher*.png  legacy square + round
        android/app/src/main/res/drawable-*/ic_launcher_foreground.png
        fastlane/metadata/android/en-US/images/icon.png        store listing
        assets/icon-512.png, icon-180.png, icon-64.png         in-app / favicon
        docs/icon.png                                          README

Size rule (same as PocketCore and ShadowCore v1.0.1): the artwork's content is
49.5 % of the canvas height in every launcher layer, centred. The ratio is
measured from the artwork's own pixels here, not hard-coded per file: the
content box comes from the image, and the canvas is padded around it. At 49.5 %
the wireframe sits inside the adaptive icon's 66 dp safe zone, so no round
launcher mask (Android, Obtainium, F-Droid) clips an outer corner off.

The adaptive foreground cannot ship the black field - the launcher puts it over
its own background - so the field is keyed out by luminance: black becomes
transparent, the grey wireframe half-transparent, the emerald and gold arrows
opaque. res/values/colors.xml carries the field colour (`ic_launcher_background`)
so the keyed layer fades into the same black it was drawn on.

The in-app marks are not the launcher icon: at 26 px in the header a centred
49.5 % tesseract is a speck, so icon-64/icon-180 crop to the symbol with an 8 %
margin and fill their square with it. The store icon stays full bleed, because
Play draws its own mask and wants the artwork, not a padded thumbnail.

Run: python3 tools/make-launcher-icons.py
"""
import os

from PIL import Image, ImageDraw

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SRC = os.path.join(ROOT, 'transact-icon-1.png')
RES = os.path.join(ROOT, 'android', 'app', 'src', 'main', 'res')
ASSETS = os.path.join(ROOT, 'assets')
DOCS = os.path.join(ROOT, 'docs')
FASTLANE = os.path.join(ROOT, 'fastlane', 'metadata', 'android', 'en-US', 'images')

BUCKETS = {
    'mdpi': (48, 108),
    'hdpi': (72, 162),
    'xhdpi': (96, 216),
    'xxhdpi': (144, 324),
    'xxxhdpi': (192, 432),
}

# PocketCore's launcher content height, measured on its ic_launcher_foreground.
CONTENT_RATIO = 0.495
# How much black surrounds the symbol in the in-app marks.
MARK_MARGIN = 0.08


def content_box(img, threshold=10):
    """The artwork's own bounding box: pixels that are not the black field."""
    mask = img.convert('L').point(lambda value: 255 if value > threshold else 0)
    box = mask.getbbox()
    if box is None:
        raise SystemExit('the source artwork is blank')
    return box


def keyed(img, threshold=6, gain=3.0):
    """Black field -> transparent, everything else alpha by luminance."""
    out = img.convert('RGBA')
    px = out.load()
    width, height = out.size
    for y in range(height):
        for x in range(width):
            r, g, b, _ = px[x, y]
            if max(r, g, b) <= threshold:
                px[x, y] = (r, g, b, 0)
            else:
                px[x, y] = (r, g, b, min(255, int(max(r, g, b) * gain)))
    return out


def fitted(img, canvas, box):
    """The whole artwork, scaled so its content box is CONTENT_RATIO of `canvas`."""
    content_height = box[3] - box[1]
    scale = (CONTENT_RATIO * canvas) / content_height
    size = max(1, round(img.size[0] * scale))
    return img.resize((size, size), Image.LANCZOS)


def centred(art, canvas, background):
    out = Image.new('RGBA', (canvas, canvas), background)
    position = ((canvas - art.size[0]) // 2, (canvas - art.size[1]) // 2)
    if art.mode == 'RGBA':
        out.paste(art, position, art)
    else:
        out.paste(art, position)
    return out


def symbol_square(img, box, size, background, margin=MARK_MARGIN):
    """The symbol alone, square, filling `size` with `margin` of black around it."""
    left, top, right, bottom = box
    cx, cy = (left + right) / 2, (top + bottom) / 2
    side = max(right - left, bottom - top) * (1 + 2 * margin)
    crop = (int(cx - side / 2), int(cy - side / 2), int(cx + side / 2), int(cy + side / 2))
    square = img.crop(crop).resize((size, size), Image.LANCZOS).convert('RGBA')
    return centred(square, size, background)


def round_mask(img):
    size = img.size[0]
    mask = Image.new('L', (size * 4, size * 4), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size * 4 - 1, size * 4 - 1), fill=255)
    mask = mask.resize((size, size), Image.LANCZOS)
    out = img.copy()
    out.putalpha(mask)
    return out


def save_opaque(img, path, colors=256):
    """An opaque PNG, quantized to a palette.

    The artwork is a glow on black, so an RGBA encode spends 34 KB on a 180 px
    mark that a 256-colour palette carries in 5 KB - and icon-64 and icon-180
    are base64-inlined into every copy of the single-file page. Nothing with an
    alpha channel goes through here: a palette would replace the keyed field
    and the round mask with an opaque square.
    """
    img.convert('RGB').quantize(colors=colors, method=Image.FASTOCTREE,
                                dither=Image.FLOYDSTEINBERG).save(path, optimize=True)


def content_ratio(path, transparent):
    """Read the written file back: content height as a share of the canvas."""
    image = Image.open(path).convert('RGBA')
    px = image.load()
    corner = px[0, 0]
    top = bottom = -1
    for y in range(image.height):
        hit = False
        for x in range(image.width):
            r, g, b, a = px[x, y]
            if a <= 8:
                continue
            if not transparent and abs(r - corner[0]) + abs(g - corner[1]) + abs(b - corner[2]) <= 24:
                continue
            hit = True
            break
        if hit:
            if top < 0:
                top = y
            bottom = y
    if top < 0:
        raise SystemExit('%s: no artwork found' % path)
    return (bottom - top + 1) / image.height


def main():
    if not os.path.exists(SRC):
        raise SystemExit('no artwork: put the approved PNG at %s' % SRC)
    image = Image.open(SRC).convert('RGB')
    box = content_box(image)
    field = image.getpixel((0, 0))
    background = field + (255,)
    keyed_art = keyed(image)

    for bucket, (legacy, fg) in BUCKETS.items():
        mip = os.path.join(RES, 'mipmap-%s' % bucket)
        drw = os.path.join(RES, 'drawable-%s' % bucket)
        os.makedirs(mip, exist_ok=True)
        os.makedirs(drw, exist_ok=True)

        square = centred(fitted(image, legacy, box), legacy, background).convert('RGB')
        square.save(os.path.join(mip, 'ic_launcher.png'), optimize=True)
        round_mask(square.convert('RGBA')).save(os.path.join(mip, 'ic_launcher_round.png'), optimize=True)

        # adaptive foreground: symbol inside the 66 dp safe zone of a 108 dp canvas
        centred(fitted(keyed_art, fg, box), fg, (0, 0, 0, 0)).save(
            os.path.join(drw, 'ic_launcher_foreground.png'), optimize=True)

    # In-app marks: the symbol, not the padded launcher canvas.
    os.makedirs(ASSETS, exist_ok=True)
    save_opaque(symbol_square(image, box, 512, background), os.path.join(ASSETS, 'icon-512.png'))
    save_opaque(symbol_square(image, box, 180, background), os.path.join(ASSETS, 'icon-180.png'))
    save_opaque(symbol_square(image, box, 64, background), os.path.join(ASSETS, 'icon-64.png'))

    # Store listing and README: full bleed, the artwork as it was drawn.
    os.makedirs(FASTLANE, exist_ok=True)
    os.makedirs(DOCS, exist_ok=True)
    save_opaque(image.resize((512, 512), Image.LANCZOS), os.path.join(FASTLANE, 'icon.png'))
    save_opaque(image.resize((512, 512), Image.LANCZOS), os.path.join(DOCS, 'icon.png'))

    print('content: %d px of %d (%.1f %% of the source)' %
          (box[3] - box[1], image.size[1], 100 * (box[3] - box[1]) / image.size[1]))
    print('target : %.1f %% of every launcher canvas' % (CONTENT_RATIO * 100))
    print('field  : #%02X%02X%02X' % field)

    checked = [(os.path.join(RES, 'drawable-xxxhdpi', 'ic_launcher_foreground.png'), True)]
    checked += [(os.path.join(RES, 'mipmap-%s' % d, name), False)
                for d in BUCKETS for name in ('ic_launcher.png', 'ic_launcher_round.png')]
    for path, transparent in checked:
        ratio = content_ratio(path, transparent)
        tolerance = 0.01 if transparent else 0.02
        print('  %s: %.1f %%' % (os.path.relpath(path, ROOT), ratio * 100))
        if abs(ratio - CONTENT_RATIO) > tolerance:
            raise SystemExit('%s is at %.1f %%, expected %.1f %%' %
                             (path, ratio * 100, CONTENT_RATIO * 100))
    print('icons written and verified')


if __name__ == '__main__':
    main()

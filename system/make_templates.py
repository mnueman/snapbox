#!/usr/bin/env python3
"""Makes the strip templates designers download from the phone page (web/templates/).

    pip install psd-tools fonttools      # only needed here, never on a booth
    python3 system/make_templates.py

For each strip in STRIPS: an SVG (Illustrator, Affinity, Inkscape, Figma), a layered PSD
(Photoshop, Procreate) and a PNG (anything else), all 1200 x 3600 with the same guide on top: the
photo boxes and a pink safe line. Also templates.json, which the booth reads to know where each
template's photo boxes are, and the steps as a PDF.

Never move the boxes of a template that has shipped: designs people already started from it would be
cut in the wrong place. Add a new one instead (and its buttons in web/index.html).
"""
import json
import sys
from pathlib import Path

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parent))
import make_handbook as book

OUT = book.REPO / "web" / "templates"
W, H = 1200, 3600
SAFE = 60                       # px from every edge: the printer can trim outside this
PINK, GREY, INK = (255, 0, 170), (205, 208, 213), (60, 62, 68)
LINE = 4
STRIPS = {
    "strip-3": ("snapbox-3-photo-strip", [[120, 560, 960, 690], [120, 1310, 960, 690], [120, 2060, 960, 690]]),
    "strip-4": ("snapbox-4-photo-strip", [[120, 180, 960, 690], [120, 990, 960, 690],
                                          [120, 1800, 960, 690], [120, 2610, 960, 690]]),
}
FONT = "BarlowCondensed-Bold.ttf"
NOTES = {
    0: ["THE BOOTH CUTS THIS BOX OUT FOR YOU", "BACKGROUNDS CAN RUN STRAIGHT BEHIND IT"],
    1: ["KEEP WORDS AND FACES INSIDE THE PINK LINE", "BACKGROUNDS GO ALL THE WAY TO THE EDGE"],
    2: ["HIDE THIS GUIDE LAYER BEFORE YOU EXPORT", "EXPORT A PNG, 1200 X 3600 PIXELS"],
}

STEPS = [
    ("Design your own strip", [
        ("p", "Start from a template, design in your usual app, export one PNG and upload it. The "
              "booth cuts out the photo boxes for you."),
        ("h", "Which file to open"),
        ("table", [
            ("Illustrator", "The .svg file (File > Open). Also Affinity, Figma, Inkscape."),
            ("Photoshop", "The .psd file. Also Procreate."),
            ("Canva, others", "The .png file, as the top picture on a 1200 x 3600 px page."),
        ]),
        ("h", "In Illustrator"),
        ("steps", [
            "Open the 3-photo or 4-photo .svg, then File > Save As to keep it as an .ai file.",
            "In the Layers panel, lock the layer that is there. That is the guide.",
            "Make a new layer and drag it below the guide. Design on that layer.",
            "Backgrounds fill the whole artboard, photo boxes too. Words stay inside the pink line.",
            "Hide the guide layer (the eye icon).",
            "File > Export > Export As. Choose PNG, tick Use Artboards, click Export, and set "
            "Resolution to Screen (72 ppi). That gives exactly 1200 x 3600 pixels.",
        ]),
        ("note", "72 ppi is right here: only the pixel size counts, and 1200 x 3600 is all the printer needs."),
    ]),
    ("Put it on the booth", [
        ("steps", [
            "On the booth, tap the printer (top right). It shows the booth's WiFi name and password.",
            "Join that WiFi on the computer or phone that has your PNG. It has no internet, so save "
            "everything you need first.",
            "In the web browser, go to  10.42.0.1:8080",
            "Scroll to Design it yourself and tap Upload 3-photo strip or Upload 4-photo strip, "
            "whichever template you used. Pick your PNG.",
            "The booth shows your strip with the photo boxes numbered. Check it, type a name and tap "
            "Add to the booth.",
            "It is on the booth within seconds, under MY DESIGNS. Updates never remove it.",
        ]),
        ("note", "If it says Not added, it tells you why. Fix that in your file and upload it again."),
    ]),
    ("What the booth accepts", [
        ("table", [
            ("File", "PNG (best) or JPG, under 25 MB. Not .ai, .svg, .psd, .pdf or .zip."),
            ("Size", "1200 x 3600 px. Bigger in the same shape is fine, up to 2500 x 7500: the booth "
                     "shrinks it."),
            ("Colour", "RGB, not CMYK."),
            ("Photo boxes", "Filled or see-through, both work. Anything see-through outside them "
                            "prints white."),
            ("Text", "At least 40 px tall. The strip is only 2 inches wide."),
        ]),
        ("h", "Art on top of a photo"),
        ("p", "To let a flower or a sticker overlap a photo, leave the rest of that photo box "
              "see-through in your PNG. The booth then keeps your overlap instead of cutting it off."),
        ("h", "Photo boxes in other places"),
        ("p", "Cut your own see-through boxes in the PNG, paint everything else, and use Add my design "
              "on the same page. The booth finds the boxes itself."),
    ]),
]


def labels(slots):
    """Every line of text on a guide: (text, size, centre x, baseline y, colour)."""
    for n, (x, y, w, h) in enumerate(slots):
        cx = x + w / 2
        yield f"PHOTO {n + 1}", 170, cx, y + h / 2 + 10, INK
        for k, line in enumerate(NOTES.get(n, [])):
            yield line, 46, cx, y + h / 2 + 110 + k * 60, INK


def svg(slots):
    """Text as outlines, so it opens the same with no fonts installed. One plain group: Illustrator
    puts all of an SVG on one layer, which is the layer to lock and hide."""
    from fontTools.pens.svgPathPen import SVGPathPen
    from fontTools.pens.transformPen import TransformPen
    from fontTools.ttLib import TTFont
    font = TTFont(book.FONTS / FONT)
    glyphs, cmap, upm = font.getGlyphSet(), font.getBestCmap(), font["head"].unitsPerEm
    hexed = lambda c: "#%02X%02X%02X" % c
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}px" height="{H}px" viewBox="0 0 {W} {H}">',
           '<g id="GUIDE_hide_before_export">']
    half = LINE / 2
    for x, y, w, h in slots:
        out.append(f'<rect x="{x + half}" y="{y + half}" width="{w - LINE}" height="{h - LINE}" '
                   f'fill="{hexed(GREY)}" stroke="{hexed(PINK)}" stroke-width="{LINE}"/>')
    for text, size, cx, base, colour in labels(slots):
        names, scale = [cmap[ord(c)] for c in text], size / upm
        x = cx - sum(glyphs[g].width for g in names) * scale / 2
        pen = SVGPathPen(glyphs, ntos=lambda v: f"{v:.1f}")
        for g in names:
            glyphs[g].draw(TransformPen(pen, (scale, 0, 0, -scale, x, base)))
            x += glyphs[g].width * scale
        out.append(f'<path fill="{hexed(colour)}" d="{pen.getCommands()}"/>')
    out.append(f'<rect x="{SAFE}" y="{SAFE}" width="{W - 2 * SAFE}" height="{H - 2 * SAFE}" '
               f'fill="none" stroke="{hexed(PINK)}" stroke-width="{LINE}"/>')
    return "\n".join(out + ["</g>", "</svg>", ""])


def guide(slots):
    """The same guide as pixels, see-through everywhere else."""
    img = Image.new("RGBA", (W, H), (255, 255, 255, 0))
    d = ImageDraw.Draw(img)
    for x, y, w, h in slots:
        d.rectangle((x, y, x + w - 1, y + h - 1), fill=GREY + (255,), outline=PINK + (255,), width=LINE)
    for text, size, cx, base, colour in labels(slots):
        d.text((cx, base), text, font=book.font(FONT, size), fill=colour + (255,), anchor="ms")
    half = LINE // 2
    d.rectangle((SAFE - half, SAFE - half, W - SAFE + half - 1, H - SAFE + half - 1),
                outline=PINK + (255,), width=LINE)
    return img


def psd(top, path):
    from psd_tools import PSDImage
    from psd_tools.constants import Compression
    doc = PSDImage.new("RGB", (W, H), color=255)
    white = Image.new("RGBA", (W, H), (255, 255, 255, 255))
    doc.create_pixel_layer(white, name="YOUR ART (paint here)")
    doc.create_pixel_layer(top, name="GUIDE (hide before export)")
    # The flat copy some apps show instead of the layers: filled in, and compressed (13 MB otherwise).
    flat = doc._record.image_data
    flat.compression = Compression.RLE
    flat.set_data([c.tobytes() for c in Image.alpha_composite(white, top).convert("RGB").split()], doc._record.header)
    doc.save(path)


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    info = {"safe": SAFE, "guide": PINK, "templates": {}}
    for key, (name, slots) in STRIPS.items():
        top = guide(slots)
        (OUT / f"{name}.svg").write_text(svg(slots))
        top.save(OUT / f"{name}.png", dpi=(600, 600))
        psd(top, OUT / f"{name}.psd")
        info["templates"][key] = {"file": name, "size": [W, H], "slots": slots}
    (OUT / "templates.json").write_text(json.dumps(info, indent=1) + "\n")
    pages = [book.draw_page(n, len(STEPS), title, blocks, "designers")
             for n, (title, blocks) in enumerate(STEPS, 1)]
    pages[0].save(OUT / "snapbox-template-steps.pdf", save_all=True, append_images=pages[1:],
                  resolution=book.DPI)
    for f in sorted(OUT.iterdir()):
        print(f"{f.stat().st_size / 1024:8.0f} KB  {f.name}")


if __name__ == "__main__":
    main()

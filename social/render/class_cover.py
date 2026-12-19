"""Draw a class's Instagram post in the house layout, the design live on Instagram since 2026-12-16.

Morlock, 2026-12-19: "I no longer want the thing to automatically frame stuff", and of the covers that put
the words wherever the photo was calmest: "this is not in the same style as the ones on IG. look at them.
create a standard for the placement of the stuff." That standard is plm
org/marketing/channels/instagram/class-post-standard.md (qc-standards §3.12, §5.9). This module ports the
code that implements it, posts-2027-01/classpost.py (``build``) and posts-2026-12-17-to-29/build.py (the
4:5 cut and ``extend_square``), so the portal draws the same picture:

- Always 1080 x 1350: a wide photo with a plain bottom edge goes in whole at the top, its own edge stretched
  down under the block; any other photo is cut to 4:5 around its focal point (:func:`compose`).
- One fixed block at the bottom, 72 px in: CLASS, the class name in capitals, "with <teacher>", and
  "<dates> · $<price>". Dark mode puts a navy fade under cream and gold words; light mode, for a light plain
  backdrop, puts ink and amber words straight on it. The words never move.

The hand-made posts chose each photo's crop and mode by eye; here the crop follows the class's focal point and
the mode the photo (:func:`mode_for`). A rule can't see the piece, so every post still gets a person's look
(qc igcover's edge sheet) before Schedule.
"""

from __future__ import annotations

from functools import cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps, ImageStat

FONTS = Path(__file__).parent / "fonts"

W, H, M = 1080, 1350, 72
LABEL_TOP, TITLE_TOP, WHO_TOP, LINE_TOP = H - 318, H - 276, H - 180, H - 114
TITLE_PX = 64
TRACK = 9
NAVY = (10, 14, 20)
INKS = {
    "dark": {"label": (238, 180, 75), "title": (250, 245, 232), "who": (238, 180, 75), "line": (244, 239, 221)},
    "light": {"label": (150, 92, 12), "title": (16, 20, 28), "who": (150, 92, 12), "line": (16, 20, 28)},
}
#: Light mode needs the words' area to be this light (WCAG luminance) and this plain (standard deviation, 0-255).
LIGHT_FLOOR, PLAIN_CEILING = 0.35, 18.0


@cache
def _title_font(size: int) -> ImageFont.FreeTypeFont:
    font = ImageFont.truetype(str(FONTS / "BaskervvilleSC-Lining-Variable.ttf"), size)
    font.set_variation_by_axes([600])
    return font


@cache
def _lato(size: int, weight: str = "Regular") -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONTS / f"Lato-{weight}.ttf"), size)


def fit(photo: Image.Image, centre: tuple[float, float]) -> Image.Image:
    """The photo cut to 1080 x 1350 around ``centre`` (fractions of its width and height), the block over its
    bottom: how build.py drew the live posts (``ImageOps.fit``). QC 2026-12-19: fit the piece, not the photo;
    shrinking a wide photo whole onto a flat band left seams and a piece too small to read (§5.6, §5.7)."""
    image = ImageOps.exif_transpose(photo).convert("RGB")
    return ImageOps.fit(image, (W, H), Image.Resampling.LANCZOS, centering=centre)


#: How many of the photo's last rows decide whether its bottom edge is plain enough to stretch.
EDGE_ROWS = 12
#: How many points the backdrop's colour across the width is reduced to before it is stretched down.
PROFILE_POINTS = 6
#: How far the photo's bottom edge is feathered into its stretched rows, in pixels.
STRETCH_FADE = 160


def _plain(band: Image.Image) -> bool:
    """Whether a strip of the photo is plain backdrop: little variation once its grain is blurred away (carpet and
    wood grain are backdrop; the piece running into the edge is not)."""
    return max(ImageStat.Stat(band.filter(ImageFilter.BoxBlur(6))).stddev) <= PLAIN_CEILING


def compose(photo: Image.Image, centre: tuple[float, float]) -> Image.Image:
    """The photo as the post shows it, 1080 x 1350 (QC 2026-12-19, round 3).

    A photo wider than 4:5 whose bottom edge is plain backdrop (a sweep, a table, a wall) goes in whole at full
    width at the top, and the space below it continues that edge: its own last row stretched down, its bottom
    feathered 160 px into it, as build.py ``extend_square`` made the live Make Two Mugs post. The words then sit
    on the backdrop and the piece stays whole. A photo whose bottom edge is busy (the piece runs into it), or one
    already 4:5 or taller, is cut to 4:5 around ``centre`` (:func:`fit`), as build.py drew the rest.
    """
    image = ImageOps.exif_transpose(photo).convert("RGB")
    if image.width * H <= image.height * W:
        return fit(image, centre)
    image = image.resize((W, max(1, round(image.height * W / image.width))), Image.Resampling.LANCZOS)
    rows = min(EDGE_ROWS, image.height)
    if not _plain(image.crop((0, image.height - rows, W, image.height))):
        return fit(image, centre)
    fade = min(STRETCH_FADE, image.height // 2)
    canvas = Image.new("RGB", (W, H))
    # The last rows reduced to a smooth curve across the width: averaged into six points and drawn back out
    # with a bicubic, so the backdrop continues as one soft surface. Any per-column colour (a board's grain, a
    # sculpture's base) would otherwise run down the post as a stripe (QC 2026-12-19, rounds 3 and 4; §5.6).
    edge = image.crop((0, image.height - rows, W, image.height)).resize((PROFILE_POINTS, 1), Image.Resampling.BOX)
    edge = edge.resize((W, 1), Image.Resampling.BICUBIC)
    canvas.paste(edge.resize((W, H - image.height + fade)), (0, image.height - fade))
    column = Image.new("L", (1, image.height))
    column.putdata([int(255 * min(1, (image.height - 1 - y) / fade)) for y in range(image.height)])
    canvas.paste(image, (0, 0), column.resize((W, image.height)))
    return canvas


def _luminance(rgb: tuple[float, ...]) -> float:
    def channel(c: float) -> float:
        c /= 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = rgb[:3]
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def mode_for(canvas: Image.Image) -> str:
    """ "light" when the words' area is a light plain backdrop, else "dark" (class-post-standard.md §4)."""
    area = canvas.crop((0, LABEL_TOP - 10, W, H))
    stat = ImageStat.Stat(area)
    plain = max(stat.stddev) <= PLAIN_CEILING
    return "light" if plain and _luminance(tuple(stat.mean)) >= LIGHT_FLOOR else "dark"


#: The fades tried, mildest first: (share of the post it covers from the bottom, strength out of 255, the row by
#: which it reaches full strength). The live posts' fade (0.46, 215, the bottom edge) first, and it is what nearly
#: every post keeps; a deeper step only when a line of the block would fall under ``MIN_CONTRAST`` on that photo.
#: The steps stay gradients, so the post still reads as the same series as the live ones (QC 2026-12-19).
FADES = ((0.46, 215, H), (0.46, 235, H), (0.5, 250, H), (0.5, 255, 1250), (0.56, 255, 1150))
#: Every letter of the block against the pixels behind it, measured per 8 px tile: 3:1, the WCAG bar for large
#: text, which all four lines are (qc-standards 1.37.1 §3.12; 4.5:1 failed the live posts themselves).
MIN_CONTRAST, TILE = 3.0, 8


@cache
def _fade(share: float = 0.46, strength: int = 215, full: int = H) -> Image.Image:
    """The navy fade's mask: nothing above ``share`` of the post from the bottom, rising on a 1.4 curve to
    ``strength`` at row ``full`` and holding it below."""
    start = H * (1 - share)
    column = Image.new("L", (1, H))
    for y in range(H):
        t = min(1.0, max(0.0, (y - start) / max(1.0, full - start)))
        column.putpixel((0, y), int(strength * t**1.4))
    return column.resize((W, H))


def worst_contrast(background: Image.Image, glyphs: Image.Image, ink: tuple[int, int, int]) -> float:
    """The lowest contrast of ``ink`` over every 8 px tile holding letter pixels, against the mean of what is behind
    those pixels in that tile. Per tile, so a dark strip in a light area can't average away."""
    ink_l, worst = _luminance(ink), 99.0
    box = glyphs.getbbox()
    if box is None:
        return worst
    for ty in range(box[1], box[3], TILE):
        for tx in range(box[0], box[2], TILE):
            tile = (tx, ty, min(tx + TILE, background.width), min(ty + TILE, background.height))
            mask = glyphs.crop(tile)
            if mask.getbbox() is None:
                continue
            mean = _luminance(tuple(ImageStat.Stat(background.crop(tile), mask).mean))
            worst = min(worst, (max(ink_l, mean) + 0.05) / (min(ink_l, mean) + 0.05))
    return worst


def title_font(text: str) -> ImageFont.FreeTypeFont:
    """Baskervville SC at 64, two points smaller at a time until the capitals fit 936 px (classpost.py)."""
    draw = ImageDraw.Draw(Image.new("L", (1, 1)))
    font = _title_font(TITLE_PX)
    while draw.textlength(text.upper(), font=font) > W - 2 * M + 4 and font.size > 2:
        font = _title_font(int(font.size) - 2)
    return font


#: One line of the block: its text, where it starts, its font and which ink it takes.
BlockLine = tuple[str, tuple[float, int], ImageFont.FreeTypeFont, str]


def _lines(title: str, who: str, line: str) -> list[BlockLine]:
    """The block's lines: (text, where, font, which ink)."""
    lines: list[BlockLine] = [(title.upper(), (M - 2, TITLE_TOP), title_font(title), "title")]
    if who:
        lines.append((f"with {who}", (M, WHO_TOP), _lato(40, "Italic"), "who"))
    lines.append((line, (M, LINE_TOP), _lato(40), "line"))
    return lines


def _label(draw: ImageDraw.ImageDraw, fill: int | tuple[int, int, int]) -> None:
    x, font = float(M), _lato(30, "Bold")
    for char in "CLASS":
        draw.text((x, LABEL_TOP), char, font=font, fill=fill)
        x += draw.textlength(char, font=font) + TRACK


def _reads(background: Image.Image, mode: str, lines: list[BlockLine]) -> bool:
    """Whether every line of the block reaches ``MIN_CONTRAST`` on ``background`` in ``mode``'s inks."""
    ink = INKS[mode]
    label = Image.new("L", (W, H))
    _label(ImageDraw.Draw(label), 255)
    if worst_contrast(background, label.point(lambda v: 255 if v > 100 else 0), ink["label"]) < MIN_CONTRAST:
        return False
    for text, where, font, key in lines:
        glyphs = Image.new("L", (W, H))
        ImageDraw.Draw(glyphs).text(where, text, font=font, fill=255)
        if worst_contrast(background, glyphs.point(lambda v: 255 if v > 100 else 0), ink[key]) < MIN_CONTRAST:
            return False
    return True


def build(canvas: Image.Image, title: str, who: str, line: str, mode: str | None = None) -> Image.Image:
    """``canvas`` (1080 x 1350, see :func:`compose`) with the house block: CLASS, ``title`` in capitals, "with
    ``who``" (left out when blank) and ``line``. posts-2027-01/classpost.py ``build``, left-aligned.

    Light mode draws ink straight on the backdrop; dark mode lays the navy fade under cream and gold. Either way
    each line is measured against the pixels behind it: a light block that won't read turns dark, and a dark one
    deepens its fade (``FADES``) until it does, keeping the deepest if none quite does.
    """
    mode = mode or mode_for(canvas)
    lines = _lines(title, who, line)
    background = canvas.copy()
    if mode == "light" and not _reads(canvas, "light", lines):
        mode = "dark"
    if mode == "dark":
        for share, strength, full in FADES:
            background = Image.composite(Image.new("RGB", (W, H), NAVY), canvas, _fade(share, strength, full))
            if _reads(background, "dark", lines):
                break
    image = background.copy()
    draw = ImageDraw.Draw(image)
    ink = INKS[mode]
    _label(draw, ink["label"])
    for text, where, font, key in lines:
        draw.text(where, text, font=font, fill=ink[key])
    return image


def line_fits(line: str) -> bool:
    """Whether the dates and price line fits between the margins at 40 px."""
    return ImageDraw.Draw(Image.new("L", (1, 1))).textlength(line, font=_lato(40)) <= W - 2 * M

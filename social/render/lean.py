"""Draw a class's Instagram post: the class photo, full bleed in its own shape, with three small lines on it.

Morlock, 2026-12-15: drop the canvas frame, "just a nice photo that people can look at without it clogging up
our shit with almost identical templated stuff"; 2026-12-19: "I no longer want the thing to automatically
frame stuff." qc-standards §3.12 and §3.13: no mat, border, window, crest or arrow; on the photo only the
class name, its dates and "with <instructor>", set small; everything else goes in the caption.

Ported from plm/programs/class-catalog/lean-ig-2026-12-15/lean.py, the design QC passed. The words go
wherever the photo is calmest, in white or near-black, whichever reads, so where they sit follows each photo
rather than one fixed layout. Every letter must reach ``MIN_CONTRAST`` against the raw photo directly behind
it, checked per 8px tile; a photo with no such place is refused (:class:`CoverDoesNotFit`), never drawn over.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import cache
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageStat

FONTS = Path(__file__).parent / "fonts"

W = 1080
#: The words stay this far inside every edge (Instagram's grid crop and its buttons).
MARGIN = 56
NAME_PX, LINE_PX = 40, 30
#: Worst 8px tile of any letter against the raw photo behind it (QC, 2026-12-16).
MIN_CONTRAST = 3.0
TILE = 8
#: (ink, halo shade): white with a soft dark halo, or near-black with a soft light one.
INKS = (((255, 255, 255), (0, 0, 0)), ((20, 20, 20), (255, 255, 255)))


class CoverDoesNotFit(ValueError):
    """No place on the photo lets every letter reach ``MIN_CONTRAST``: pick another photo or crop."""


@dataclass(frozen=True)
class _Line:
    text: str
    font: ImageFont.FreeTypeFont
    bbox: tuple[int, int, int, int]
    dy: int


@cache
def _font(name: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONTS / name), size)


#: The shapes Instagram takes for a single photo, width over height: 4:5 portrait to 1.91:1 landscape.
NARROWEST, WIDEST = 4 / 5, 1.91


def frame(
    photo: Image.Image,
    centre: tuple[float, float],
    square: tuple[int, int, int] | None = None,
    ratio: float | None = None,
) -> Image.Image:
    """The photo as the post shows it, W pixels wide: the whole photo in its own shape, never cut to a template.

    A photo narrower than 4:5 or wider than 1.91:1 is trimmed to that limit around ``centre`` (pixels), the only
    trim Instagram forces; a 4:5 cut of a wide photo chopped the mug handles and the plates' edges (samples,
    2026-12-19, qc-standards §3.7). ``square``, (left, top, side) in the photo's pixels, is the class's chosen
    square from Edit Layout and is used exactly, as the team framed it. ``ratio`` asks for that shape instead.
    """
    photo = photo.convert("RGB")
    if square is not None:
        x, y, side = square
        return photo.crop((x, y, x + side, y + side)).resize((W, W), Image.Resampling.LANCZOS)
    ratio = ratio or min(max(photo.width / photo.height, NARROWEST), WIDEST)
    box_w, box_h = photo.width, round(photo.width / ratio)
    if box_h > photo.height:
        box_w, box_h = round(photo.height * ratio), photo.height
    x = min(max(round(centre[0] - box_w / 2), 0), photo.width - box_w)
    y = min(max(round(centre[1] - box_h / 2), 0), photo.height - box_h)
    return photo.crop((x, y, x + box_w, y + box_h)).resize((W, round(W / ratio)), Image.Resampling.LANCZOS)


def _safe_x(width: int, height: int, box_w: int) -> tuple[int, int]:
    """Left and right limits for the words: inside the centre 3:4 tile Instagram's profile grid shows, when they
    fit there; a landscape photo's tile is too narrow for them, so they use its whole width inside the margin."""
    trim = max(0, round((width - height * 3 / 4) / 2))
    if width - 2 * (trim + MARGIN) < box_w:
        trim = 0
    return trim + MARGIN, width - trim - MARGIN


def _spots(width: int, height: int, box_w: int, box_h: int) -> dict[str, tuple[int, int]]:
    lo, hi = _safe_x(width, height, box_w)
    return {
        "bottom-left": (lo, height - MARGIN - box_h),
        "bottom-right": (hi - box_w, height - MARGIN - box_h),
        "top-left": (lo, MARGIN),
        "top-right": (hi - box_w, MARGIN),
        "top-center": ((width - box_w) // 2, MARGIN),
        "bottom-center": ((width - box_w) // 2, height - MARGIN - box_h),
    }


def _by_calm(image: Image.Image, places: dict[str, tuple[int, int]], box_w: int, box_h: int) -> list[str]:
    """Spot names, least detail first, so the words don't sit on the work."""
    edges = image.convert("L").filter(ImageFilter.FIND_EDGES)

    def busy(name: str) -> float:
        x, y = places[name]
        return float(ImageStat.Stat(edges.crop((x, y, x + box_w, y + box_h))).mean[0])

    return sorted(places, key=busy)


def _luminance(rgb: tuple[float, ...]) -> float:
    """WCAG relative luminance of an sRGB colour."""

    def channel(c: float) -> float:
        c /= 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = rgb[:3]
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def contrast(a: float, b: float) -> float:
    """The WCAG contrast ratio of two luminances."""
    return (max(a, b) + 0.05) / (min(a, b) + 0.05)


def worst_contrast(background: Image.Image, glyphs: Image.Image, ink: tuple[int, int, int]) -> float:
    """The lowest ink contrast over every TILE x TILE tile that holds letter pixels.

    Per tile, never over the whole box: a box mean let a dark wood strip inside a light wall average away, and
    black ink landed on the strip (QC, 2026-12-16, Picture Framing).
    """
    ink_l = _luminance(ink)
    worst = 99.0
    bbox = glyphs.getbbox()
    if not bbox:
        return worst
    for ty in range(bbox[1], bbox[3], TILE):
        for tx in range(bbox[0], bbox[2], TILE):
            box = (tx, ty, min(tx + TILE, background.width), min(ty + TILE, background.height))
            mask = glyphs.crop(box)
            if not mask.getbbox():
                continue
            mean = ImageStat.Stat(background.crop(box), mask).mean
            worst = min(worst, contrast(ink_l, _luminance(tuple(mean))))
    return worst


def _layout(name: str, lines: list[str]) -> tuple[list[_Line], int, int]:
    """The lines with their fonts and offsets, and the block's width and height."""
    draw = ImageDraw.Draw(Image.new("L", (1, 1)))
    name_font, line_font = _font("Lato-Semibold.ttf", NAME_PX), _font("Lato-Regular.ttf", LINE_PX)
    laid, dy = [], 0
    for text, font in [(name, name_font), *((line, line_font) for line in lines)]:
        left, top, right, bottom = (round(n) for n in draw.textbbox((0, 0), text, font=font))
        laid.append(_Line(text, font, (left, top, right, bottom), dy))
        # Line height from the font, not the glyphs, so "with" and "Jan" sit on an even rhythm.
        ascent, descent = font.getmetrics()
        dy += (bottom - top) + 10 if font is name_font else ascent + descent - 4
    box_w = max(line.bbox[2] for line in laid)
    box_h = laid[-1].dy + laid[-1].bbox[3] - laid[-1].bbox[1]
    return laid, box_w, box_h


def _x_of(line: _Line, x: int, box_w: int, align: str) -> int:
    width = line.bbox[2]
    offset = box_w - width if align == "right" else (box_w - width) // 2 if align == "center" else 0
    return x + offset - line.bbox[0]


def _letters(size: tuple[int, int], laid: list[_Line], x: int, y: int, box_w: int, align: str) -> Image.Image:
    """The letter pixels themselves, as a hard mask: what the reader's eye has to separate."""
    mask = Image.new("L", size, 0)
    draw = ImageDraw.Draw(mask)
    for line in laid:
        draw.text((_x_of(line, x, box_w, align), y + line.dy - line.bbox[1]), line.text, font=line.font, fill=255)
    return mask.point(lambda v: 255 if v > 100 else 0)


def _ink(
    image: Image.Image, laid: list[_Line], x: int, y: int, box_w: int, align: str, ink: tuple, shade: tuple
) -> Image.Image:
    """The photo with a soft halo of the opposite tone as wide as the letters (no box, no band), then the words."""
    soft = Image.new("L", image.size, 0)
    draw = ImageDraw.Draw(soft)
    for line in laid:
        draw.text((_x_of(line, x, box_w, align), y + line.dy - line.bbox[1]), line.text, font=line.font, fill=255)
    halo = soft.filter(ImageFilter.GaussianBlur(9)).point(lambda v: min(255, int(v * 0.55)))
    out = image.copy()
    out.paste(Image.new("RGB", image.size, shade), (0, 0), halo)
    draw = ImageDraw.Draw(out)
    for line in laid:
        draw.text((_x_of(line, x, box_w, align), y + line.dy - line.bbox[1]), line.text, font=line.font, fill=ink)
    return out


def _best_ink(image: Image.Image, glyphs: Image.Image) -> tuple[float, tuple, tuple]:
    """The ink that reads best over these letters, judged on the raw photo (the halo doesn't count)."""
    scored = [(worst_contrast(image, glyphs, ink), ink, shade) for ink, shade in INKS]
    return max(scored, key=lambda s: s[0])


def _candidates(
    image: Image.Image, laid: list[_Line], box_w: int, box_h: int
) -> list[tuple[float, int, int, tuple, tuple]]:
    """Every grid-safe place for the words, a tile apart, with its estimated worst contrast for each ink, best first.

    Fast enough for a daily redraw of every class: the photo is shrunk so one pixel is one tile's mean, and the
    words' footprint (the tiles they touch) is slid over it with a running lightest and darkest, so each place
    costs nothing extra. Estimates only: the caller confirms a place with :func:`worst_contrast`.
    """
    cols, rows = image.width // TILE, image.height // TILE
    means = image.resize((cols, rows), Image.Resampling.BOX)
    light = Image.new("L", means.size)
    raw = means.convert("RGB").tobytes()
    light.frombytes(bytes(round(_luminance(tuple(raw[i : i + 3])) * 255) for i in range(0, len(raw), 3)))
    letters = _letters((box_w, box_h), laid, 0, 0, box_w, "left")
    tiles_w, tiles_h = -(-box_w // TILE), -(-box_h // TILE)
    footprint = letters.resize((tiles_w, tiles_h), Image.Resampling.BOX).point(lambda v: 255 if v else 0)
    lo, hi = _safe_x(image.width, image.height, box_w)
    x0, y0 = -(-lo // TILE), -(-MARGIN // TILE)
    x1, y1 = (hi - box_w) // TILE, (image.height - MARGIN - box_h) // TILE
    if x1 < x0 or y1 < y0:
        return []
    width, height = x1 - x0 + 1, y1 - y0 + 1
    lightest = darkest = None
    for dy in range(tiles_h):
        for dx in range(tiles_w):
            if not footprint.getpixel((dx, dy)):
                continue
            under = light.crop((x0 + dx, y0 + dy, x0 + dx + width, y0 + dy + height))
            lightest = under if lightest is None else ImageChops.lighter(lightest, under)
            darkest = under if darkest is None else ImageChops.darker(darkest, under)
    if lightest is None or darkest is None:
        return []
    found = []
    for (ink, shade), worst in zip(INKS, (lightest, darkest), strict=True):
        ink_l = _luminance(ink)
        for i, value in enumerate(worst.tobytes()):
            # Every place is kept: the estimate is rougher than the exact check, so a place just under the bar
            # here can pass there (Make a Cup!'s photo, 2026-12-19). The caller confirms the best few exactly.
            found.append((contrast(ink_l, value / 255), (x0 + i % width) * TILE, (y0 + i // width) * TILE, ink, shade))
    return sorted(found, key=lambda c: -c[0])


#: How many of the search's best places are confirmed exactly before giving up.
CONFIRM = 40


def cover(photo: Image.Image, name: str, lines: list[str]) -> Image.Image:
    """``photo`` (already W wide, see :func:`frame`) with ``name`` over ``lines`` in its calmest readable place.

    Raises:
        CoverDoesNotFit: no place lets every letter reach ``MIN_CONTRAST``.
    """
    image = photo.convert("RGB")
    laid, box_w, box_h = _layout(name, [line for line in lines if line])
    places = _spots(image.width, image.height, box_w, box_h)
    tried = []
    for spot in _by_calm(image, places, box_w, box_h):
        x, y = places[spot]
        align = spot.split("-")[1]
        score, ink, shade = _best_ink(image, _letters(image.size, laid, x, y, box_w, align))
        tried.append(f"{spot} {score:.2f}:1")
        if score >= MIN_CONTRAST:
            return _ink(image, laid, x, y, box_w, align, ink, shade)
    # None of the six named spots reads (a busy photo): search the grid-safe area, then confirm each place exactly.
    for _estimate, x, y, ink, shade in _candidates(image, laid, box_w, box_h)[:CONFIRM]:
        if worst_contrast(image, _letters(image.size, laid, x, y, box_w, "left"), ink) >= MIN_CONTRAST:
            return _ink(image, laid, x, y, box_w, "left", ink, shade)
    raise CoverDoesNotFit(
        f"The words can't be set at {MIN_CONTRAST:g}:1 anywhere on this photo ({', '.join(tried)}). "
        "Pick another photo or crop in Edit Layout."
    )


def post(
    photo: Image.Image,
    centre: tuple[float, float],
    square: tuple[int, int, int] | None,
    name: str,
    lines: list[str],
) -> tuple[Image.Image, str]:
    """The class post's picture and ``""``, or the bare photo and why the words could not go on it.

    The photo's own shape first; a wide busy photo with nowhere calm at full width tries a square, then a 4:5 cut,
    each around ``centre``, which give the words more height (samples, 2026-12-19: Make a Cup!, Start Your Zoo).
    A square the team chose is used as it is, with no other shape tried.
    """
    shapes = [frame(photo, centre, square)]
    if square is None:
        own = shapes[0].width / shapes[0].height
        shapes += [frame(photo, centre, ratio=r) for r in (1.0, NARROWEST) if r < own - 0.01]
    problem: CoverDoesNotFit | None = None
    for shape in shapes:
        try:
            return cover(shape, name, lines), ""
        except CoverDoesNotFit as refused:
            problem = refused
    return shapes[0], str(problem)

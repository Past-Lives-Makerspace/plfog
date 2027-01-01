"""The shared drawing kit for the monthly catalog and the newsletter: sizes, fonts, tracked lines, foil.

It drew a class's two framed Instagram slides (a photo window on linen and a kraft note) until
2026-12-19, when Morlock retired that print: "I no longer want the thing to automatically frame stuff."
Class posts are drawn by ``social.render.lean`` now, and the frame's pictures are gone from ``assets/``.
"""

from __future__ import annotations

from functools import cache
from pathlib import Path

from urllib.parse import urlsplit

from django.conf import settings
from PIL import Image, ImageDraw, ImageFont, ImageOps

HERE = Path(__file__).parent
ASSETS, FONTS = HERE / "assets", HERE / "fonts"

W, H = 1080, 1350
#: Text is drawn this many times larger, then scaled down, so the letterpress edges can sit a fraction of a pixel off.
SS = 2

INK = (10, 10, 10)

MEASURE = 724  # the catalog's titles never run wider than its photo window


def book_lines() -> tuple[str, str]:
    """The booking lines every class slide and catalog page ends on, naming the public classes site.

    Read from ``BOOK_BASE_URL``, the one booking address every channel uses, never typed here: the slides
    said "members.pastlives.space/classes" while every other channel said classes.pastlives.space
    (QC, 2026-12-11). That host sends its root to the catalog, so the bare host is the whole address.
    """
    return (f"Book at {urlsplit(settings.BOOK_BASE_URL).netloc}", "Class sizes are small. Link in bio.")


@cache
def _font(name: str, size: float, weight: int) -> ImageFont.FreeTypeFont:
    font = ImageFont.truetype(str(FONTS / name), round(size * SS))
    font.set_variation_by_axes([weight])
    return font


#: Baskervville SC with 0-9 mapped to its lining figures (fonts/README.md): upstream draws "101" as short
#: old-style "ıoı", and Pillow without raqm can't turn on the font's own ``lnum`` (QC, 2026-12-11).
TITLE_FONT = "BaskervvilleSC-Lining-Variable.ttf"


def _title_font(size: float) -> ImageFont.FreeTypeFont:
    return _font(TITLE_FONT, size, 600)


def _text_font(size: float) -> ImageFont.FreeTypeFont:
    return _font("LibreCaslonText-Variable.ttf", size, 400)


def _italic_font(size: float) -> ImageFont.FreeTypeFont:
    return _font("LibreCaslonText-Italic-Variable.ttf", size, 400)


@cache
def _asset(name: str) -> Image.Image:
    return Image.open(ASSETS / name).convert("RGBA")


# -- Text: tracked lines, balanced wrapping, drawn into an alpha mask ----------------------------------


def _width(text: str, font: ImageFont.FreeTypeFont, track: float) -> float:
    """A line's width at SS scale; CSS letter-spacing adds ``track`` after every character, the last too."""
    return font.getlength(text) + track * len(text) if track else font.getlength(text)


def _lines(text: str, font: ImageFont.FreeTypeFont, track: float, measure: float) -> list[str]:
    """Greedy word wrap, the way a browser breaks lines."""
    lines: list[str] = []
    for word in text.split():
        if lines and _width(f"{lines[-1]} {word}", font, track) <= measure:
            lines[-1] = f"{lines[-1]} {word}"
        else:
            lines.append(word)
    return lines or [""]


def _balanced(text: str, font: ImageFont.FreeTypeFont, track: float, measure: float) -> list[str]:
    """CSS text-wrap: balance: the same number of lines as greedy wrapping, as even in width as they go."""
    greedy = _lines(text, font, track, measure)
    if len(greedy) < 2:
        return greedy
    # The narrowest measure that still wraps to the same number of lines, found by halving.
    low, high = 0.0, measure
    while high - low > 1:
        mid = (low + high) / 2
        if len(_lines(text, font, track, mid)) == len(greedy):
            high = mid
        else:
            low = mid
    return _lines(text, font, track, high)


def _draw_line(
    mask: Image.Image,
    text: str,
    font: ImageFont.FreeTypeFont,
    centre_x: float,
    top: float,
    leading: float,
    track: float,
) -> None:
    """Draw one centred line into ``mask`` (SS scale); ``top`` is the line box's top, CSS half-leading included."""
    ascent, descent = font.getmetrics()
    baseline = top + (leading - (ascent + descent)) / 2 + ascent
    x = centre_x - _width(text, font, track) / 2
    draw = ImageDraw.Draw(mask)
    if not track:
        draw.text((x, baseline), text, font=font, fill=255, anchor="ls")
        return
    for ch in text:
        draw.text((x, baseline), ch, font=font, fill=255, anchor="ls")
        x += font.getlength(ch) + track


def _scaled_alpha(mask: Image.Image, alpha: int) -> Image.Image:
    return mask.point(lambda v: v * alpha // 255)


def _tinted(mask: Image.Image, rgba: tuple[int, int, int, int]) -> Image.Image:
    layer = Image.new("RGBA", mask.size, rgba[:3] + (0,))
    layer.putalpha(_scaled_alpha(mask, rgba[3]))
    return layer


# -- Photos ------------------------------------------------------------------------------------------


def _cover(photo: Image.Image, size: int, focus: tuple[float, float]) -> Image.Image:
    """CSS background-size: cover at background-position ``focus`` (percent)."""
    photo = ImageOps.exif_transpose(photo).convert("RGB")
    scale = size / min(photo.width, photo.height)
    resized = photo.resize(
        (max(size, round(photo.width * scale)), max(size, round(photo.height * scale))), Image.Resampling.LANCZOS
    )
    left = round((resized.width - size) * focus[0] / 100)
    top = round((resized.height - size) * focus[1] / 100)
    return resized.crop((left, top, left + size, top + size))

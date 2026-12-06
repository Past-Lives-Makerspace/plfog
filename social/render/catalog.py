"""Draw a month's catalog carousel (1080x1350 slides) from the approved December 2026 book design.

The same templater as ``slides``: pictures exported from the approved cover and pages with their blanks
left empty (``assets/cover-plate.png``, ``page-plate.png``, ``page-plate-building.png``, ``page-window.png``,
``swipe.png``), and the layout rules from plm/programs/class-catalog/catalog-mock (mock.py ``book``, pages.py).

Cover: the month in gold foil, then every class with its guild and first date on a dotted leader, then
the swipe arrow. Inside pages: two classes a page in date order, photo and words alternating sides;
the last page carries the booking line, and the gold building when it has room (one class).
"""

from __future__ import annotations

from dataclasses import dataclass

from PIL import Image, ImageDraw

from social.render.slides import (
    INK,
    SS,
    H,
    W,
    _asset,
    _balanced,
    _cover,
    _draw_line,
    _italic_font,
    _text_font,
    _tinted,
    _title_font,
    _width,
)


@dataclass(frozen=True)
class CatalogClass:
    """One class as the catalog lists it."""

    title: str
    guild: str
    first_date: str  # "Dec 5": the cover's right-hand column
    photo: Image.Image
    focus: tuple[float, float]
    when: str
    who: str
    price: str


def _plain_ink(canvas: Image.Image, mask: Image.Image, colour: tuple[int, int, int] = INK) -> None:
    layer = _tinted(mask, colour + (255,))
    canvas.alpha_composite(layer.resize((mask.width // SS, mask.height // SS), Image.Resampling.LANCZOS))


# -- Cover -------------------------------------------------------------------------------------------

COVER_TITLE_TOP, COVER_LIST_TOP = 219.6, 333  # the month title's first line box; the list's top edge
LEADER = (138, 122, 92, 255)


def _cover_title(canvas: Image.Image, month_name: str) -> None:
    text = f"{month_name} Classes".upper()
    size = 66
    while _width(text, _title_font(size), 0.1 * size * SS) > 940 * SS and size > 44:
        size -= 2
    font, leading = _title_font(size), size * 1.05 * SS
    mask = Image.new("L", (W * SS, H * SS), 0)
    _draw_line(mask, text, font, W * SS / 2, COVER_TITLE_TOP * SS, leading, 0.1 * size * SS)
    foil = _asset("foil-gold.png").resize((W * SS, 420 * SS))
    fill = Image.new("RGBA", mask.size, (0, 0, 0, 0))
    fill.paste(foil, (0, round(COVER_TITLE_TOP * SS + leading / 2 - 210 * SS)))
    body = fill.copy()
    body.putalpha(mask)
    canvas.alpha_composite(body.resize((W, H), Image.Resampling.LANCZOS))


def _cover_list(canvas: Image.Image, classes: list[CatalogClass]) -> float:
    """The dotted list; returns its bottom edge (1x px). Two columns past twelve classes, without the guilds."""
    two = len(classes) > 12
    size, pad = (21, 5) if two else (28, 7)
    width, left = (900, 90) if two else (880, 100)
    col_w = (width - 52) / 2 if two else width
    per_col = -(-len(classes) // 2) if two else len(classes)
    row_h = size * 1.12 + 2 * pad
    text_font, italic, guild_font = _text_font(size), _italic_font(size), _title_font(size * 0.56)
    mask = Image.new("L", (W * SS, H * SS), 0)
    dots = Image.new("L", (W * SS, H * SS), 0)
    draw = ImageDraw.Draw(dots)
    for i, item in enumerate(classes):
        col, row = divmod(i, per_col) if two else (0, i)
        x0 = (left + col * (col_w + 52)) * SS
        top = (COVER_LIST_TOP + row * row_h + pad) * SS
        leading = size * 1.12 * SS
        title_w = _width(item.title, text_font, 0)
        _draw_line(mask, item.title, text_font, x0 + title_w / 2, top, leading, 0)
        x = x0 + title_w
        if not two and item.guild:
            guild = item.guild.upper()
            guild_w = _width(guild, guild_font, 0.12 * size * 0.56 * SS)
            x += 0.7 * size * 0.56 * SS
            _draw_line(mask, guild, guild_font, x + guild_w / 2, top + leading * 0.06, leading, 0.12 * size * 0.56 * SS)
            x += guild_w
        date_w = _width(item.first_date, italic, 0)
        x1 = x0 + col_w * SS
        _draw_line(mask, item.first_date, italic, x1 - date_w / 2, top, leading, 0)
        ascent, descent = text_font.getmetrics()
        baseline = top + (leading - (ascent + descent)) / 2 + ascent
        y = baseline - 4 * SS + 2 * SS
        dot = x + 8 * SS
        while dot + 2 * SS < x1 - date_w - 8 * SS:
            draw.rectangle((dot, y, dot + 2 * SS, y + 2 * SS), fill=255)
            dot += 4 * SS
    _plain_ink(canvas, dots, LEADER[:3])
    _plain_ink(canvas, mask)
    return COVER_LIST_TOP + per_col * row_h


def cover(month_name: str, classes: list[CatalogClass]) -> Image.Image:
    canvas = _asset("cover-plate.png").copy()
    _cover_title(canvas, month_name)
    bottom = _cover_list(canvas, classes)
    swipe = _asset("swipe.png")
    canvas.alpha_composite(swipe, (W // 2 - swipe.width // 2, round(bottom + 26) - 4))
    return canvas.convert("RGB")


# -- Inside pages ------------------------------------------------------------------------------------

BLOCK_TOPS, BLOCK_H, BLOCK_LEFT, BLOCK_W = (110, 620), 470, 100, 880
WIN, PHOTO, GAP = 444, 420, 54
TXT_W = BLOCK_W - WIN - GAP


def _block(canvas: Image.Image, item: CatalogClass, top: int, flip: bool) -> None:
    win_x = BLOCK_LEFT + (BLOCK_W - WIN if flip else 0)
    win_y = top + (BLOCK_H - WIN) // 2
    canvas.paste(_cover(item.photo, PHOTO, item.focus), (win_x + 12, win_y + 12))
    canvas.alpha_composite(_asset("page-window.png"), (win_x, win_y))

    txt_x = BLOCK_LEFT + (0 if flip else WIN + GAP)
    centre = (txt_x + TXT_W / 2) * SS
    title_font, track = _title_font(34), 0.12 * 34 * SS
    title_lines = _balanced(item.title.upper(), title_font, track, (TXT_W - 6.8) * SS)
    guild_lines = _balanced(item.guild, _italic_font(23), 0, TXT_W * SS) if item.guild else []
    body_font = _text_font(24)
    facts = [_balanced(f, body_font, 0, TXT_W * SS) for f in (item.when, f"Class with {item.who}") if f]
    price = [item.price] if item.price else []
    height = (
        3.4
        + len(title_lines) * 34 * 1.3
        + 8.5
        + 18
        + (-10 + len(guild_lines) * 23 * 1.4 + 14 if guild_lines else 0)
        + sum(len(f) for f in facts) * 24 * 1.55
        + (6 + 24 * 1.55 if price else 0)
    )
    y = (top + (BLOCK_H - height) / 2 + 3.4) * SS
    mask = Image.new("L", (W * SS, H * SS), 0)
    for line in title_lines:
        _draw_line(mask, line, title_font, centre, y, 34 * 1.3 * SS, track)
        y += 34 * 1.3 * SS
    y += (8.5 + 18) * SS
    if guild_lines:
        y -= 10 * SS
        for line in guild_lines:
            _draw_line(mask, line, _italic_font(23), centre, y, 23 * 1.4 * SS, 0)
            y += 23 * 1.4 * SS
        y += 14 * SS
    for fact in facts:
        for line in fact:
            _draw_line(mask, line, body_font, centre, y, 24 * 1.55 * SS, 0)
            y += 24 * 1.55 * SS
    for line in price:
        y += 6 * SS
        _draw_line(mask, line, body_font, centre, y, 24 * 1.55 * SS, 0)
    _plain_ink(canvas, mask)


def _book_line(canvas: Image.Image, bottom: float) -> None:
    font, leading = _italic_font(22), 22 * 1.6 * SS
    mask = Image.new("L", (W * SS, H * SS), 0)
    top = (H - bottom) * SS - 2 * leading
    for i, line in enumerate(("Book at members.pastlives.space/classes", "Class sizes are small. Link in bio.")):
        _draw_line(mask, line, font, W * SS / 2, top + i * leading, leading, 0)
    _plain_ink(canvas, mask, (58, 58, 58))


def page(pair: list[CatalogClass], last: bool) -> Image.Image:
    with_building = last and len(pair) == 1
    canvas = _asset("page-plate-building.png" if with_building else "page-plate.png").copy()
    for i, item in enumerate(pair):
        _block(canvas, item, BLOCK_TOPS[i], flip=i % 2 == 1)
    if with_building:
        _book_line(canvas, 60 + 413 + 30)
    elif last:
        _book_line(canvas, 92)
    else:
        swipe = _asset("swipe.png")
        canvas.alpha_composite(swipe, (W // 2 - swipe.width // 2, H - 92 - 44 - 4))
    return canvas.convert("RGB")


def carousel(month_name: str, classes: list[CatalogClass]) -> list[Image.Image]:
    """The cover, then the inside pages, two classes a page in the order given (date order)."""
    pairs = [classes[i : i + 2] for i in range(0, len(classes), 2)]
    return [cover(month_name, classes)] + [page(pair, n == len(pairs) - 1) for n, pair in enumerate(pairs)]

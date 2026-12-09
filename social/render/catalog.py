"""Draw a month's catalog carousel (1080x1350 slides) from the approved December 2026 book design.

The same templater as ``slides``: pictures exported from the approved cover and pages with their blanks
left empty (``assets/cover-plate.png``, ``page-plate.png``, ``page-plate-building.png``, ``page-window.png``,
``swipe.png``), and the layout rules from plm/programs/class-catalog/catalog-mock (mock.py ``book``, pages.py).

Cover: the month in gold foil, then every class with its guild and first date on a dotted leader, then
the swipe arrow. Each name is measured against its line first (``cover_layout``, #1551): it shrinks, then
wraps, and a cover that still cannot fit raises ``CoverDoesNotFit`` rather than printing text over text. Inside pages: two classes a page in date order, photo and words alternating sides;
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


#: The least dot leader a row keeps between its name (and guild) and its date, and the gap at each end of it.
MIN_LEADER, LEADER_GAP = 24, 8
#: A name too wide for its line first shrinks, down to this share of the list's size, then wraps to two lines.
MIN_SHRINK = 0.85
#: The top of the gold building drawn on the cover plate (measured on ``assets/cover-plate.png``).
ART_TOP = 886
#: The list's lowest edge: its text never prints over the building.
LIST_LIMIT = ART_TOP - 8
#: The list's sizes and row padding, largest first: one column (with guilds) up to twelve classes, two past it.
#: A list too tall at its first size steps down before the cover is refused.
ONE_COLUMN_SIZES, TWO_COLUMN_SIZES = ((28, 7), (26, 6), (24, 6)), ((21, 5), (20, 5), (19, 4))
COLUMN_GAP = 52


class CoverDoesNotFit(ValueError):
    """The cover's list cannot be drawn without text running into other text (#1551).

    Raised instead of drawing a broken cover; ``social.class_posts.file_catalog`` puts the message on the post.
    """


@dataclass(frozen=True)
class CoverLine:
    """One line of text on the cover, in 1x pixels: its box from ``left`` to ``right``, line box from ``top``."""

    text: str
    left: float
    right: float
    top: float
    size: float


@dataclass(frozen=True)
class CoverRow:
    """Where one class sits on the cover: its name (one or two lines), guild, dot leader and date."""

    title: tuple[CoverLine, ...]
    guild: CoverLine | None
    date: CoverLine
    leader: tuple[float, float]
    column: tuple[float, float]
    bottom: float


def _shrunk_sizes(size: float) -> list[float]:
    """The list's size, then one point smaller at a time down to ``MIN_SHRINK`` of it."""
    sizes = [size]
    while sizes[-1] - 1 >= size * MIN_SHRINK:
        sizes.append(sizes[-1] - 1)
    return sizes


def _fit_title(title: str, width: float, last_room: float, size: float) -> tuple[float, list[str]]:
    """The size and lines (SS scale widths) a name fits at: one line if it can, shrunk if that helps, else two.

    ``width`` is the column, ``last_room`` what the last line leaves for the name beside its guild, leader
    and date. Two lines break at the word that evens them out most.

    Raises:
        CoverDoesNotFit: Not even two lines at the smallest size hold it.
    """
    for candidate in _shrunk_sizes(size):
        if _width(title, _text_font(candidate), 0) <= last_room:
            return candidate, [title]
    words = title.split()
    for candidate in _shrunk_sizes(size):
        font = _text_font(candidate)
        breaks = []
        for cut in range(1, len(words)):
            first, second = " ".join(words[:cut]), " ".join(words[cut:])
            w1, w2 = _width(first, font, 0), _width(second, font, 0)
            if w1 <= width and w2 <= last_room:
                breaks.append((abs(w1 - w2), first, second))
        if breaks:
            _gap, first, second = min(breaks)
            return candidate, [first, second]
    raise CoverDoesNotFit(
        f'"{title}" is too long for its line on the catalog cover, even on two lines. Shorten the class name.'
    )


def cover_layout(classes: list[CatalogClass]) -> list[CoverRow]:
    """Measure the cover's dotted list: every name, guild, leader and date in place, in 1x pixels.

    One column of up to twelve classes with their guilds; past twelve, two columns without them. A name too
    wide for its line shrinks a little, then wraps to two lines; the row grows with it, so nothing below moves
    into it and no name reaches its leader, its date or the other column. A list then too tall for the space
    above the building steps down a size or two.

    Raises:
        CoverDoesNotFit: A name fits no way at all, or the list would print over the building even at its
            smallest size.
    """
    sizes = TWO_COLUMN_SIZES if len(classes) > 12 else ONE_COLUMN_SIZES
    for size, pad in sizes:
        rows = _layout_at(classes, size, pad)
        if not rows or max(row.bottom for row in rows) <= LIST_LIMIT:
            return rows
    raise CoverDoesNotFit(
        f"The catalog cover's list of {len(classes)} classes runs into the building at the foot of the page. "
        "Shorten the longest class names."
    )


def _layout_at(classes: list[CatalogClass], size: float, pad: float) -> list[CoverRow]:
    """:func:`cover_layout` at one list size, without the height check."""
    two = len(classes) > 12
    width, left = (900, 90) if two else (880, 100)
    col_w = (width - COLUMN_GAP) / 2 if two else width
    per_col = -(-len(classes) // 2) if two else len(classes)
    leading = size * 1.12
    italic, guild_size = _italic_font(size), size * 0.56
    guild_font, guild_track = _title_font(guild_size), 0.12 * guild_size * SS
    tops = [float(COVER_LIST_TOP), float(COVER_LIST_TOP)]
    rows = []
    for i, item in enumerate(classes):
        col = i // per_col if two else 0
        x0 = left + col * (col_w + COLUMN_GAP)
        x1 = x0 + col_w
        top = tops[col] + pad
        date_w = _width(item.first_date, italic, 0) / SS
        guild_text = item.guild.upper() if item.guild and not two else ""
        guild_w = _width(guild_text, guild_font, guild_track) / SS if guild_text else 0.0
        guild_gap = 0.7 * guild_size if guild_text else 0.0
        last_room = col_w - date_w - MIN_LEADER - 2 * LEADER_GAP - guild_gap - guild_w
        title_size, lines = _fit_title(item.title, col_w * SS, last_room * SS, size)
        font = _text_font(title_size)
        title = tuple(
            CoverLine(line, x0, x0 + _width(line, font, 0) / SS, top + n * leading, title_size)
            for n, line in enumerate(lines)
        )
        last = title[-1]
        guild = None
        if guild_text:
            guild_left = last.right + guild_gap
            guild = CoverLine(guild_text, guild_left, guild_left + guild_w, last.top + leading * 0.06, guild_size)
        date = CoverLine(item.first_date, x1 - date_w, x1, last.top, size)
        leader = ((guild or last).right + LEADER_GAP, date.left - LEADER_GAP)
        bottom = top + len(lines) * leading + pad
        tops[col] = bottom
        rows.append(CoverRow(title, guild, date, leader, (x0, x1), bottom))
    return rows


def _cover_list(canvas: Image.Image, classes: list[CatalogClass]) -> float:
    """Draw the dotted list (:func:`cover_layout`); returns its bottom edge (1x px).

    Raises:
        CoverDoesNotFit: As :func:`cover_layout`; nothing is drawn.
    """
    rows = cover_layout(classes)
    size = rows[0].date.size if rows else 28  # the list's size: every date is drawn at it
    leading = size * 1.12 * SS
    base_font, italic = _text_font(size), _italic_font(size)
    mask = Image.new("L", (W * SS, H * SS), 0)
    dots = Image.new("L", (W * SS, H * SS), 0)
    draw = ImageDraw.Draw(dots)
    for row in rows:
        for line in row.title:
            centre = (line.left + line.right) / 2 * SS
            _draw_line(mask, line.text, _text_font(line.size), centre, line.top * SS, leading, 0)
        if row.guild is not None:
            guild = row.guild
            track = 0.12 * guild.size * SS
            centre = (guild.left + guild.right) / 2 * SS
            _draw_line(mask, guild.text, _title_font(guild.size), centre, guild.top * SS, leading, track)
        date = row.date
        _draw_line(mask, date.text, italic, (date.left + date.right) / 2 * SS, date.top * SS, leading, 0)
        ascent, descent = base_font.getmetrics()
        baseline = date.top * SS + (leading - (ascent + descent)) / 2 + ascent
        y = baseline - 2 * SS
        dot = row.leader[0] * SS
        while dot + 2 * SS < row.leader[1] * SS:
            draw.rectangle((dot, y, dot + 2 * SS, y + 2 * SS), fill=255)
            dot += 4 * SS
    _plain_ink(canvas, dots, LEADER[:3])
    _plain_ink(canvas, mask)
    return max(row.bottom for row in rows) if rows else float(COVER_LIST_TOP)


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


def pages(classes: list[CatalogClass]) -> list[Image.Image]:
    """The inside pages, two classes a page in the order given (date order)."""
    pairs = [classes[i : i + 2] for i in range(0, len(classes), 2)]
    return [page(pair, n == len(pairs) - 1) for n, pair in enumerate(pairs)]


def carousel(month_name: str, classes: list[CatalogClass]) -> list[Image.Image]:
    """The cover, then the inside pages.

    Raises:
        CoverDoesNotFit: The cover's list cannot be drawn cleanly (:func:`cover_layout`).
    """
    return [cover(month_name, classes), *pages(classes)]

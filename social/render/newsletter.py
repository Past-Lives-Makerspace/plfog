"""Draw a month's class newsletter as pictures, from the approved December 2026 email (Morlock, 2026-12-05).

The December email went out as live text over a linen background image, and Gmail's dark mode on iPhone
turned the text light while leaving the linen light: unreadable for every reader in that mode. Gmail
recolours every colour in an email but never an image, so the newsletter is drawn here as pictures, one
per section, laid out at phone width (480 css px, drawn at 2x) so the type reads at full size on a phone.

``sections`` returns rows of :class:`Piece`: the cover (the guilds as chapters, each class under its
guild), the intro line, a heading per guild, and per class its photo, words and a Sign up button. A row
with a button is three pieces side by side, and only the button carries a link (Morlock: "only the sign
up buttons are actually buttons"). Every piece's ``alt`` holds its words, for readers with images off.

The approved source: plm/org/marketing/newsletters/2026-12-class-catalog (build.py, slices.py).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from PIL import Image, ImageDraw, ImageFont

from social.render import catalog
from social.render.slides import INK, SS, TITLE_FONT, H, W, _asset, _draw_line, _font, _lines

#: The email's column, css px; everything is drawn at twice this.
COLUMN = 480
SCALE = 2
PX = COLUMN * SCALE  # 960
MARGIN = 32 * SCALE
MEASURE = PX - 2 * MARGIN

GOLD = (154, 122, 53)
MUTED = (107, 93, 68)
WHITE = (255, 255, 255)


@dataclass(frozen=True)
class NewsletterClass:
    """One class as the newsletter shows it; ``photo`` is its best square, already cropped."""

    title: str
    guild: str
    first_date: str  # "Dec 12": the cover's right-hand column
    photo: Image.Image | None
    when: str
    who: str
    price: str
    about: str
    link: str
    seats_note: str = ""


@dataclass(frozen=True)
class AnyTimeClass:
    """A schedule-with-the-instructor class: no dates, so one line and its Sign up button (2026-12-11)."""

    title: str
    who: str
    price: str
    link: str


#: What a saved piece holds instead of its pixels (:meth:`Piece.release`).
_RELEASED = Image.new("RGB", (1, 1))


@dataclass
class Piece:
    """One picture in the email: its image (2x), the link it carries (only a button has one) and its words."""

    image: Image.Image
    link: str = ""
    alt: str = ""
    css_width: float = field(init=False)

    def __post_init__(self) -> None:
        self.css_width = self.image.width / SCALE

    def release(self) -> None:
        """Let go of the pixels once the picture is saved; its width, link and words stay for the email."""
        self.image = _RELEASED


def _px_font(kind: str, px: float) -> ImageFont.FreeTypeFont:
    """A font ``px`` pixels high on the 2x canvas (the slide helpers size for their own SS scale)."""
    name, weight = {
        "title": (TITLE_FONT, 600),
        "text": ("LibreCaslonText-Variable.ttf", 400),
        "italic": ("LibreCaslonText-Italic-Variable.ttf", 400),
    }[kind]
    return _font(name, px / SS, weight)


def _linen(height: int, offset: int) -> Image.Image:
    """The linen, cut at ``offset`` down the page so consecutive sections continue one cloth."""
    tile = _asset("newsletter-linen.jpg").convert("RGB")
    out = Image.new("RGB", (PX, height))
    y = -(offset % tile.height)
    while y < height:
        out.paste(tile, (0, y))
        y += tile.height
    return out


class _Page:
    """Draws sections down one continuous linen page and cuts each into its own picture."""

    def __init__(self, sink: Callable[[list[Piece]], None] | None = None) -> None:
        self.offset = 0
        self.rows: list[list[Piece]] = []
        self.sink = sink

    def flush(self) -> None:
        """Hand every finished row to the sink and forget it. A row is finished once the next one starts: its
        caller draws on a section's canvas right after asking for it. Without a sink the rows are kept."""
        if self.sink is None:
            return
        for row in self.rows:
            self.sink(row)
        self.rows = []

    def section(self, height: int, alt: str = "") -> tuple[Image.Image, ImageDraw.ImageDraw]:
        self.flush()
        canvas = _linen(height, self.offset)
        self.offset += height
        self.rows.append([Piece(canvas, alt=alt)])
        return canvas, ImageDraw.Draw(canvas)

    def button(self, label: str, link: str, alt: str, centred: bool = False, height: int = 84) -> None:
        """A row of [linen | button | linen]; only the button links."""
        self.flush()
        font = _px_font("text", 30)
        width = round(font.getlength(label)) + 2 * 40
        left = (PX - width) // 2 if centred else MARGIN
        band = _linen(height, self.offset)
        self.offset += height
        button = band.crop((left, 0, left + width, height))
        draw = ImageDraw.Draw(button)
        draw.rounded_rectangle((0, 0, width - 1, height - 1), radius=6, fill=INK)
        draw.text((width / 2, height / 2), label, font=font, fill=WHITE, anchor="mm")
        self.rows.append(
            [
                Piece(band.crop((0, 0, left, height))),
                Piece(button, link=link, alt=alt),
                Piece(band.crop((left + width, 0, PX, height))),
            ]
        )


def _text_height(lines: list[str], px: float, leading: float) -> int:
    return round(len(lines) * px * leading)


def _write(
    draw: ImageDraw.ImageDraw,
    x: float,
    top: float,
    lines: list[str],
    font: ImageFont.FreeTypeFont,
    px: float,
    leading: float,
    fill: tuple[int, int, int],
    centre: bool = False,
) -> float:
    """Draw lines from ``top``; returns the bottom. Left-aligned at ``x`` unless ``centre``."""
    line_h = px * leading
    for i, line in enumerate(lines):
        ascent, descent = font.getmetrics()
        baseline = top + i * line_h + (line_h - (ascent + descent)) / 2 + ascent
        draw.text((x, baseline), line, font=font, fill=fill, anchor="ms" if centre else "ls")
    return top + len(lines) * line_h


def _wrap(text: str, font: ImageFont.FreeTypeFont, measure: float) -> list[str]:
    return _lines(text, font, 0, measure)


# -- The cover: the guilds as chapters ----------------------------------------------------------------

COVER_BOTTOM = 852  # the building's roof on the cover plate, less a margin (1x px)


def _chapter_rows(chapters: list[tuple[str, list[NewsletterClass]]], size: float) -> float:
    head, row = size * 0.78 * 1.6, size * 1.12 + 10
    return sum(head + len(cs) * row + size * 0.55 for _g, cs in chapters)


def chapter_cover(month_name: str, chapters: list[tuple[str, list[NewsletterClass]]]) -> Image.Image:
    """The catalog's cover plate with the month in foil, then each guild in gold capitals and its classes
    under it on a dotted leader to the first date. A month too full for the plate falls back to the
    catalog's own cover (every class, date order)."""
    size = 28.0
    while size > 18 and catalog.COVER_LIST_TOP + _chapter_rows(chapters, size) > COVER_BOTTOM:
        size -= 1
    if catalog.COVER_LIST_TOP + _chapter_rows(chapters, size) > COVER_BOTTOM:
        flat = [c for _g, cs in chapters for c in cs]
        return catalog.cover(month_name, [_as_catalog(c) for c in flat]).resize((PX, round(H * PX / W)))
    canvas = _asset("cover-plate.png").copy()
    catalog._cover_title(canvas, month_name)
    gold = Image.new("L", (W * SS, H * SS), 0)
    ink = Image.new("L", (W * SS, H * SS), 0)
    dots = Image.new("L", (W * SS, H * SS), 0)
    dot_draw = ImageDraw.Draw(dots)
    text_font, italic = catalog._text_font(size), catalog._italic_font(size)
    head_size = size * 0.78
    head_font = catalog._title_font(head_size)
    left, width = 100, 880
    y = float(catalog.COVER_LIST_TOP)
    for guild, classes in chapters:
        leading = head_size * 1.6 * SS
        _draw_line(gold, guild.upper(), head_font, W * SS / 2, y * SS, leading, 0.2 * head_size * SS)
        y += head_size * 1.6
        for item in classes:
            top, leading = (y + 5) * SS, size * 1.12 * SS
            title_w = catalog._width(item.title, text_font, 0)
            _draw_line(ink, item.title, text_font, left * SS + title_w / 2, top, leading, 0)
            date_w = catalog._width(item.first_date, italic, 0)
            x1 = (left + width) * SS
            _draw_line(ink, item.first_date, italic, x1 - date_w / 2, top, leading, 0)
            ascent, descent = text_font.getmetrics()
            baseline = top + (leading - (ascent + descent)) / 2 + ascent - 2 * SS
            dot = left * SS + title_w + 8 * SS
            while dot + 2 * SS < x1 - date_w - 8 * SS:
                dot_draw.rectangle((dot, baseline, dot + 2 * SS, baseline + 2 * SS), fill=255)
                dot += 4 * SS
            y += size * 1.12 + 10
        y += size * 0.55
    catalog._plain_ink(canvas, gold, GOLD)
    catalog._plain_ink(canvas, dots, catalog.LEADER[:3])
    catalog._plain_ink(canvas, ink, INK)
    return canvas.convert("RGB").resize((PX, round(H * PX / W)), Image.Resampling.LANCZOS)


def _as_catalog(item: NewsletterClass) -> catalog.CatalogClass:
    return catalog.CatalogClass(
        title=item.title, guild=item.guild, first_date=item.first_date, photo=item.photo or Image.new("RGB", (8, 8), (244, 238, 226)),
        focus=(50, 50), when=item.when, who=item.who, price=item.price,
    )  # fmt: skip


# -- The page -----------------------------------------------------------------------------------------


def sections(
    month_name: str,
    chapters: list[tuple[str, list[NewsletterClass]]],
    catalog_url: str,
    any_time: list[AnyTimeClass] | None = None,
    sink: Callable[[list[Piece]], None] | None = None,
) -> list[list[Piece]]:
    """The whole email as rows of pictures, top to bottom; the Book any time classes after the dated ones.

    With ``sink``, each row goes to it as soon as it is drawn and none is kept (the list comes back empty), so a
    month's email never holds all its pictures at once: the 512 MiB worker was killed partway through the
    January 2027 email (bugs/2026-12-23-newsletter-held-every-picture).
    """
    page = _Page(sink)
    names = ", ".join(c.title for _g, cs in chapters for c in cs)
    cover = chapter_cover(month_name, chapters)
    page.rows.append([Piece(cover, alt=f"Past Lives Makerspace: {month_name} classes. {names}")])

    intro = "Here's more information on what's being taught this month."
    font = _px_font("text", 34)
    lines = _wrap(intro, font, MEASURE)
    canvas, draw = page.section(56 + _text_height(lines, 34, 1.55) + 8, alt=intro)
    _write(draw, PX / 2, 56, lines, font, 34, 1.55, INK, centre=True)

    for guild, classes in chapters:
        _heading(page, guild)
        for item in classes:
            _class(page, item)

    if any_time:
        _heading(page, "Book any time")
        note = "Pick a time with the instructor."
        canvas, draw = page.section(round(30 * 1.4) + 12, alt=note)
        _write(draw, PX / 2, 0, [note], _px_font("italic", 30), 30, 1.4, MUTED, centre=True)
        for flexible in any_time:
            _any_time(page, flexible)

    closing = "See every class and sign up:"
    canvas, draw = page.section(72 + 52, alt=closing)
    _write(draw, PX / 2, 72, [closing], _px_font("text", 34), 34, 1.4, INK, centre=True)
    page.button(f"All {month_name} classes", catalog_url, f"All {month_name} classes", centred=True, height=92)
    address = "Past Lives Makerspace · 2808 SE 9th Ave, Portland"
    canvas, draw = page.section(40 + 44 + 48, alt=address)
    _write(draw, PX / 2, 40, [address], _px_font("text", 26), 26, 1.5, MUTED, centre=True)
    page.flush()
    return page.rows


def _heading(page: _Page, words: str) -> None:
    """A section's name in tracked gold capitals over a short gold rule (a guild, or Book any time)."""
    head = words.upper()
    canvas, draw = page.section(68 + 44 + 24 + 12, alt=words)
    head_font = _px_font("title", 30)
    track = 0.24 * 30
    width = sum(head_font.getlength(ch) + track for ch in head) - track
    x = (PX - width) / 2
    for ch in head:
        draw.text((x, 68 + 30), ch, font=head_font, fill=GOLD, anchor="ls")
        x += head_font.getlength(ch) + track
    draw.rectangle(((PX - 160) / 2, 68 + 44, (PX + 160) / 2, 68 + 44 + 2), fill=GOLD)


def _any_time(page: _Page, item: AnyTimeClass) -> None:
    """A Book any time class: its title, then "with <who> · <price>", then its Sign up button."""
    title_font, italic = _px_font("text", 36), _px_font("italic", 30)
    title_lines = _wrap(item.title, title_font, MEASURE)
    byline = f"with {item.who} · {item.price}" if item.who else item.price
    height = 24 + _text_height(title_lines, 36, 1.25) + 4 + round(30 * 1.4) + 12
    canvas, draw = page.section(height, alt=f"{item.title}. {byline}")
    y = _write(draw, MARGIN, 24, title_lines, title_font, 36, 1.25, INK) + 4
    _write(draw, MARGIN, y, [byline], italic, 30, 1.4, MUTED)
    page.button("Sign up", item.link, f"Sign up: {item.title}", height=76)
    page.section(28)


def _class(page: _Page, item: NewsletterClass) -> None:
    """A class: photo full width, then its words, then the Sign up button, then a gap."""
    title_font, italic, text = _px_font("text", 42), _px_font("italic", 30), _px_font("text", 32)
    body = _px_font("text", 30)
    title_lines = _wrap(item.title, title_font, MEASURE)
    about_lines = _wrap(item.about, body, MEASURE) if item.about else []
    when_lines = _wrap(item.when, text, MEASURE)
    words = [item.title, f"with {item.who}", item.when, item.price, item.seats_note, item.about]
    height = (
        (28 + MEASURE + 28 if item.photo is not None else 28)
        + _text_height(title_lines, 42, 1.2) + 8
        + round(30 * 1.4) + 18
        + _text_height(when_lines, 32, 1.4) + round(32 * 1.4)
        + (round(30 * 1.4) if item.seats_note else 0)
        + (24 + _text_height(about_lines, 30, 1.55) if about_lines else 0)
        + 28
    )  # fmt: skip
    canvas, draw = page.section(height, alt=". ".join(w for w in words if w))
    y: float = 28
    if item.photo is not None:
        canvas.paste(item.photo.convert("RGB").resize((MEASURE, MEASURE), Image.Resampling.LANCZOS), (MARGIN, 28))
        y += MEASURE + 28
    y = _write(draw, MARGIN, y, title_lines, title_font, 42, 1.2, INK) + 8
    y = _write(draw, MARGIN, y, [f"with {item.who}"], italic, 30, 1.4, MUTED) + 18
    y = _write(draw, MARGIN, y, when_lines, text, 32, 1.4, INK)
    y = _write(draw, MARGIN, y, [item.price], text, 32, 1.4, INK)  # the price on its own line
    if item.seats_note:
        y = _write(draw, MARGIN, y, [item.seats_note], italic, 30, 1.4, GOLD)
    if about_lines:
        _write(draw, MARGIN, y + 24, about_lines, body, 30, 1.55, INK)
    page.button("Sign up", item.link, f"Sign up: {item.title}")
    page.section(40)

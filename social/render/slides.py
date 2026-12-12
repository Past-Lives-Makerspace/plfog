"""Draw a class's two Instagram slides (1080x1350) from the approved December 2026 design.

A template is a picture with blanks plus the rules for filling them (Morlock, 2026-12-05: "give it a
template based on the texture and rules that we made"). The pictures are in ``assets/``, exported from
the approved slides in plm/programs/class-catalog with their blanks left empty, so every fixed pixel
(linen, swipe arrow, window bevel, crest, kraft, note sheet, tape) is the approved one. This module only
fills the blanks: the class photo in the window, the gold-foil title, the black facts and the note on the
back. The numbers are the approved layout's (class-catalog/single.py, layout B, 2026-12-04).

Front: crest and title hang above the window, the photo fills the window, the facts sit below it.
Back: a cream note taped to a framer's kraft dust cover, carrying the class's own words, every date,
who teaches it and the price.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

from urllib.parse import urlsplit

from django.conf import settings
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

HERE = Path(__file__).parent
ASSETS, FONTS = HERE / "assets", HERE / "fonts"

W, H = 1080, 1350
#: Text is drawn this many times larger, then scaled down, so the letterpress edges can sit a fraction of a pixel off.
SS = 2

INK = (10, 10, 10)
PIT = (60, 40, 10, round(0.38 * 255))  # the shaded upper-left wall of a letter pressed into the board
LIP = (255, 255, 255, round(0.75 * 255))  # the board's rim below it, catching the light

# The front's fixed layout (single.py, layout B): the window, the title's foot, the facts' top.
WINDOW_XY, PHOTO_XY, PHOTO_PX = (150, 294), (167, 311), 745
TITLE_FOOT = 264  # the title block ends 30px above the window
CREST_GAP = 16  # crest to title
MEASURE = 724  # titles and facts never run wider than the window


def taught_by(who: str) -> str:
    """The instructor line on both slides and under the Edit Layout cropper: "Taught by <name>".

    One wording for every place: the front said "Class with <name>" under a title that often already says
    "with <name>", right after a dates line that says "class" (QC, 2026-12-11).
    """
    return f"Taught by {who}"


def book_lines() -> tuple[str, str]:
    """The booking lines every class slide and catalog page ends on, naming the public classes site.

    Read from ``BOOK_BASE_URL``, the one booking address every channel uses, never typed here: the slides
    said "members.pastlives.space/classes" while every other channel said classes.pastlives.space
    (QC, 2026-12-11). That host sends its root to the catalog, so the bare host is the whole address.
    """
    return (f"Book at {urlsplit(settings.BOOK_BASE_URL).netloc}", "Class sizes are small. Link in bio.")


FACTS_TOP, FACTS_SIZE, FACTS_LEADING, FACTS_TRACK = 1103, 26, 1.55, 0.12
#: The facts never run past three lines, and their ink stays this clear of the gold swipe arrow, whose top
#: edge is at ``ARROW_TOP`` on front-plate.png (QC, 2026-12-11: #19's "($250)" sat on the arrow).
FACTS_MAX_LINES, ARROW_TOP, ARROW_CLEARANCE = 3, 1244, 24


class SlideDoesNotFit(ValueError):
    """The front's facts can't be set in three lines clear of the arrow; the slide is refused, never drawn over."""


@dataclass(frozen=True)
class ClassSlides:
    """What a class's slides say. Built from a class record by ``social.render.from_class`` (part 3)."""

    title: str
    photo: Image.Image
    #: Where the photo's centre of interest sits, as CSS background-position percentages (50, 50 = centre).
    focus: tuple[float, float] = (50.0, 50.0)
    when: str = ""
    who: str = ""
    price: str = ""
    about: str = ""
    date_label: str = ""
    date_lines: list[str] = field(default_factory=list)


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


def _shifted(mask: Image.Image, dx: float, dy: float) -> Image.Image:
    return ImageChops.offset(mask, round(dx * SS), round(dy * SS))


def _press(
    canvas: Image.Image,
    mask: Image.Image,
    fill: Image.Image,
    pit: tuple[int, int, int, int] = PIT,
    lip: tuple[int, int, int, int] = LIP,
    depth: tuple[float, float, float, float] = (0.8, 1.0, 0.8, 1.2),
) -> None:
    """Letterpress ``fill`` through ``mask`` onto ``canvas``: a lit lip down-right, a shaded wall up-left (SS scale)."""
    pit_dx, pit_dy, lip_dx, lip_dy = depth
    layer = Image.new("RGBA", mask.size, (0, 0, 0, 0))
    layer.paste(Image.new("RGBA", mask.size, lip), (0, 0), _scaled_alpha(_shifted(mask, lip_dx, lip_dy), lip[3]))
    layer.alpha_composite(_tinted(_shifted(mask, -pit_dx, -pit_dy), pit))
    body = fill.copy()
    body.putalpha(ImageChops.multiply(fill.getchannel("A"), mask))
    layer.alpha_composite(body)
    small = layer.resize((mask.width // SS, mask.height // SS), Image.Resampling.LANCZOS)
    canvas.alpha_composite(small)


def _scaled_alpha(mask: Image.Image, alpha: int) -> Image.Image:
    return mask.point(lambda v: v * alpha // 255)


def _tinted(mask: Image.Image, rgba: tuple[int, int, int, int]) -> Image.Image:
    layer = Image.new("RGBA", mask.size, rgba[:3] + (0,))
    layer.putalpha(_scaled_alpha(mask, rgba[3]))
    return layer


def _ink(mask: Image.Image) -> Image.Image:
    """Black ink with a slight bleed into the paper: softened by a fraction of a pixel, then firmed up."""
    soft = mask.filter(ImageFilter.GaussianBlur(0.45 * SS))
    layer = Image.new("RGBA", mask.size, INK + (0,))
    layer.putalpha(soft.point(lambda v: min(255, round(v * 1.5))))
    return layer


# -- Front -------------------------------------------------------------------------------------------


def _title_layout(title: str) -> tuple[float, float, list[str]]:
    """Size, line height and lines for the gold title: one line from 42px down to 36px, else 34px on two."""
    caps = title.upper()
    for size in range(42, 35, -1):
        font = _title_font(size)
        if len(_lines(caps, font, 0.14 * size * SS, MEASURE * SS)) == 1:
            return size, 1.35, [caps]
    font = _title_font(34)
    return 34, 1.25, _balanced(caps, font, 0.14 * 34 * SS, MEASURE * SS)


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


def front(slides: ClassSlides) -> Image.Image:
    """Slide one: the framed print."""
    canvas = _asset("front-plate.png").copy()
    canvas.paste(_cover(slides.photo, PHOTO_PX, slides.focus), PHOTO_XY)
    canvas.alpha_composite(_asset("front-window.png"), WINDOW_XY)

    size, leading_em, lines = _title_layout(slides.title)
    font, leading = _title_font(size), size * leading_em * SS
    title_top = TITLE_FOOT * SS - leading * len(lines)
    mask = Image.new("L", (W * SS, H * SS), 0)
    for i, line in enumerate(lines):
        _draw_line(mask, line, font, W * SS / 2, title_top + i * leading, leading, 0.14 * size * SS)
    foil = _asset("foil-gold.png").resize((W * SS, 420 * SS))
    fill = Image.new("RGBA", mask.size, (0, 0, 0, 0))
    fill.paste(foil, (0, round(title_top + leading * len(lines) / 2 - 210 * SS)))
    _press(canvas, mask, fill)

    crest = _asset("front-crest.png")
    canvas.alpha_composite(crest, (W // 2 - crest.width // 2, round(title_top / SS) - CREST_GAP - crest.height + 4))

    font, leading, track = _text_font(FACTS_SIZE), FACTS_SIZE * FACTS_LEADING * SS, FACTS_TRACK * FACTS_SIZE * SS
    mask = Image.new("L", (W * SS, H * SS), 0)
    y: float = FACTS_TOP * SS
    for line in _fact_lines(slides):
        _draw_line(mask, line, font, W * SS / 2, y, leading, track)
        y += leading
    box = mask.getbbox()
    if box is not None and box[3] / SS > ARROW_TOP - ARROW_CLEARANCE:
        raise SlideDoesNotFit(f"The facts under the photo reach the arrow: {slides.when!r}.")
    _press(canvas, mask, _ink(mask), depth=(0.5, 0.6, 0.5, 0.7))
    return canvas.convert("RGB")


def _fact_lines(slides: ClassSlides) -> list[str]:
    """The facts under the photo as set lines: the dates line, who teaches, the price, in at most three lines.

    A dates line too long for one line first drops its opening "2-day class" part (the back says it), so
    "2-day class · Jan 9 to 10 or 23 to 24 · 9 AM to 12 PM" sets as "Jan 9 to 10 or 23 to 24 · 9 AM to 12 PM".

    Raises:
        SlideDoesNotFit: Still more than three lines.
    """
    font, track = _text_font(FACTS_SIZE), FACTS_TRACK * FACTS_SIZE * SS
    rest = [
        line
        for line in (taught_by(slides.who) if slides.who else "", f"({slides.price})" if slides.price else "")
        if line
    ]
    whens = [slides.when] if slides.when else []
    parts = slides.when.split(" · ")
    if len(parts) > 2:
        whens.append(" · ".join(parts[1:]))
    for when in whens or [""]:
        lines = [line for fact in [when, *rest] if fact for line in _balanced(fact, font, track, MEASURE * SS)]
        if len(lines) <= FACTS_MAX_LINES:
            return lines
    raise SlideDoesNotFit(f"The facts under the photo run past {FACTS_MAX_LINES} lines: {slides.when!r}.")


# -- Back --------------------------------------------------------------------------------------------

NOTE_LEFT, NOTE_W, NOTE_PAD = 150, 780, (74, 78, 70)  # padding: top, sides, bottom
NOTE_MAX_H = 1150  # a longer note gives up text size, 25px down to 20px
NOTE_TILT = 1.3  # degrees, anticlockwise


@dataclass
class _Block:
    lines: list[str]
    font: ImageFont.FreeTypeFont
    leading: float  # SS px
    track: float = 0
    gap_before: float = 0  # SS px
    alpha: int = 255


def _note_blocks(slides: ClassSlides, about_size: int) -> list[_Block]:
    inner = (NOTE_W - 2 * NOTE_PAD[1]) * SS
    title_font = _title_font(38)
    blocks = [
        _Block(
            _balanced(slides.title.upper(), title_font, 0.14 * 38 * SS, inner),
            title_font,
            38 * 1.3 * SS,
            0.14 * 38 * SS,
        )
    ]
    about_font = _text_font(about_size)
    about = _lines(slides.about, about_font, 0, inner)
    if len(about) > 1 and len(about[-1].split()) == 1:
        # One word alone on the last line (QC, 2026-12-11: "picked / up."): even the lines out instead.
        about = _balanced(slides.about, about_font, 0, inner)
    blocks.append(_Block(about, about_font, about_size * 1.5 * SS, gap_before=(26 + 1 + 28) * SS))
    if slides.date_label:
        label_font = _text_font(17)
        blocks.append(
            _Block([slides.date_label.upper()], label_font, 17 * 1.2 * SS, 0.22 * 17 * SS, 34 * SS, round(0.8 * 255))
        )
    date_font = _text_font(25)
    dates: list[str] = []
    for line in slides.date_lines:
        dates += line.split(" · ") if len(line) > 38 else [line]
    blocks.append(_Block(dates, date_font, 25 * 1.6 * SS, gap_before=(10 if slides.date_label else 30) * SS))
    foot_font = _text_font(22)
    foot = [taught_by(slides.who), f"({slides.price})" if slides.price else ""]
    blocks.append(_Block(foot, foot_font, 22 * 1.6 * SS, gap_before=40 * SS))
    blocks.append(
        _Block(
            list(book_lines()),
            _italic_font(22),
            22 * 1.6 * SS,
        )
    )
    return blocks


def _blocks_height(blocks: list[_Block]) -> float:
    return sum(block.gap_before + block.leading * len(block.lines) for block in blocks)


NOTE_MARGIN = 140  # room around the note for the tape and the shadows


def _note_sheet(note_h: int) -> Image.Image:
    """The cream sheet (curled corners) with its contact, near and lifted shadows, at SS scale."""
    m = NOTE_MARGIN
    note = Image.new("RGBA", ((NOTE_W + 2 * m) * SS, (note_h + 2 * m) * SS), (0, 0, 0, 0))
    box = (m - 14, m - 10, m + NOTE_W + 14, m + note_h + 16)
    sheet = _asset("note-sheet.png").resize(((box[2] - box[0]) * SS, (box[3] - box[1]) * SS))
    shape = Image.new("L", note.size, 0)
    shape.paste(sheet.getchannel("A"), (box[0] * SS, box[1] * SS))
    for blur, dx, dy, alpha in ((1.5, 0, 1, 0.45), (10, 0, 7, 0.38), (22, 2, 16, 0.30)):
        shadow = _shifted(shape, dx, dy).filter(ImageFilter.GaussianBlur(blur * SS / 2))
        note.alpha_composite(_tinted(shadow, (35, 18, 2, round(alpha * 255))))
    note.alpha_composite(sheet, (box[0] * SS, box[1] * SS))
    return note


def _note_masks(blocks: list[_Block], size: tuple[int, int]) -> tuple[Image.Image, Image.Image]:
    """The note's words and its short rule as alpha masks, at SS scale."""
    mask_ink, mask_rule = Image.new("L", size, 0), Image.new("L", size, 0)
    centre = (NOTE_MARGIN + NOTE_W / 2) * SS
    y: float = (NOTE_MARGIN + NOTE_PAD[0]) * SS
    for i, block in enumerate(blocks):
        y += block.gap_before
        if i == 1:  # the short rule between the title and the description
            rule_y = y - (28 + 1) * SS
            box = (centre - 30 * SS, rule_y, centre + 30 * SS, rule_y + SS)
            ImageDraw.Draw(mask_rule).rectangle(box, fill=round(0.5 * 255))
        target = Image.new("L", size, 0)
        for line in block.lines:
            if line:
                _draw_line(target, line, block.font, centre, y, block.leading, block.track)
            y += block.leading
        mask_ink = ImageChops.lighter(mask_ink, _scaled_alpha(target, block.alpha))
    return mask_ink, mask_rule


def _tape(note: Image.Image) -> None:
    """Two strips of white artist's tape across the top corners (note at 1x scale)."""
    m = NOTE_MARGIN
    for name, left, top, angle, mirror in (
        ("tape-0.png", m - 96, m + 2, 36, False),
        ("tape-1.png", m + NOTE_W + 96 - 250, m - 2, -33, True),
    ):
        tape = _asset(name)
        tape = tape.resize((250, round(tape.height * 250 / tape.width)))
        if mirror:
            tape = ImageOps.mirror(tape)
        turned = tape.rotate(angle, expand=True, resample=Image.Resampling.BICUBIC)
        drop = _tinted(_shifted(turned.getchannel("A"), 0, 0.8), (40, 22, 5, 71)).filter(ImageFilter.GaussianBlur(0.8))
        at = (round(left + tape.width / 2 - turned.width / 2), round(top + tape.height / 2 - turned.height / 2))
        note.alpha_composite(drop, at)
        note.alpha_composite(turned, at)


def back(slides: ClassSlides) -> Image.Image:
    """Slide two: the back of the frame, a note taped to the kraft dust cover."""
    for about_size in range(25, 19, -1):
        blocks = _note_blocks(slides, about_size)
        note_h = round(NOTE_PAD[0] + _blocks_height(blocks) / SS + NOTE_PAD[2])
        if note_h <= NOTE_MAX_H:
            break
    note = _note_sheet(note_h)
    mask_ink, mask_rule = _note_masks(blocks, note.size)
    ink = _ink(mask_ink)
    ink.alpha_composite(_tinted(mask_rule, INK + (255,)))
    words = Image.new("RGBA", (note.width // SS, note.height // SS), (0, 0, 0, 0))
    pit, lip = (60, 40, 10, 77), (255, 255, 255, 179)
    _press(words, ImageChops.lighter(mask_ink, mask_rule), ink, pit=pit, lip=lip, depth=(0.4, 0.5, 0.4, 0.6))
    note = note.resize(words.size, Image.Resampling.LANCZOS)
    note.alpha_composite(words)
    _tape(note)
    note = note.rotate(NOTE_TILT, expand=False, resample=Image.Resampling.BICUBIC)
    canvas = _asset("dust-cover.jpg").resize((W, H)).copy()
    canvas.alpha_composite(note, (NOTE_LEFT - NOTE_MARGIN, round(H / 2 - note_h / 2) - NOTE_MARGIN))
    return canvas.convert("RGB")

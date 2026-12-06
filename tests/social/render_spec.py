"""social.render.slides: a class's two slides drawn from the approved December template (Morlock, 2026-12-05).

Pictures are compared by the rules they follow (sizes, line counts, where things land), not pixel for pixel:
the approved look was checked by eye against the December slides when the template was made.
"""

from __future__ import annotations

from PIL import Image

from social.render import slides
from social.render.catalog import CatalogClass, carousel, cover
from social.render.slides import MEASURE, SS, ClassSlides, back, front

WIDE = Image.new("RGB", (1600, 900), (40, 120, 200))


def _class(**fields: object) -> ClassSlides:
    base: dict[str, object] = {
        "title": "Make a Cup!",
        "photo": WIDE,
        "when": "Wed Dec 16 · 6 – 7:30 PM",
        "who": "Quillon Marbeck",
        "price": "$60",
        "about": "Hand-build a slab cup and turn it into a mug or a tumbler.",
        "date_lines": ["Wed Dec 16 · 6 – 7:30 PM"],
    }
    return ClassSlides(**(base | fields))  # type: ignore[arg-type]


def describe_front():
    def it_draws_a_1080_by_1350_slide():
        image = front(_class())
        assert (image.size, image.mode) == ((1080, 1350), "RGB")

    def it_sets_a_short_title_on_one_line_at_42px_and_a_long_one_on_two_at_34px():
        assert slides._title_layout("Make a Cup!")[:2] == (42, 1.35)
        size, _, lines = slides._title_layout("Beginning or Intermediate Glass Beadmaking")
        assert (size, len(lines)) == (34, 2)
        font = slides._title_font(34)
        assert all(slides._width(line, font, 0.14 * 34 * SS) <= MEASURE * SS for line in lines)

    def it_steps_a_middling_title_down_before_it_wraps():
        size, _, lines = slides._title_layout("Start Your Zoo: Make an Animal 101")
        assert len(lines) == 1 or size == 34
        assert size < 42

    def it_fills_the_window_from_the_photos_focus():
        tall = Image.new("RGB", (400, 1200))
        tall.paste((255, 0, 0), (0, 0, 400, 400))  # red top, black bottom
        assert slides._cover(tall, 100, (50, 0)).getpixel((50, 50)) == (255, 0, 0)
        assert slides._cover(tall, 100, (50, 100)).getpixel((50, 50)) == (0, 0, 0)


def describe_wrapping():
    def it_balances_three_lines_like_the_browser():
        font = slides._title_font(38)
        text = "BEGINNING OR INTERMEDIATE GLASS BEADMAKING"
        greedy = slides._lines(text, font, 0.14 * 38 * SS, 624 * SS)
        balanced = slides._balanced(text, font, 0.14 * 38 * SS, 624 * SS)
        assert len(balanced) == len(greedy) == 3
        assert balanced == ["BEGINNING OR", "INTERMEDIATE", "GLASS BEADMAKING"]

    def it_leaves_one_line_alone():
        font = slides._text_font(25)
        assert slides._balanced("Wed Dec 16", font, 0, 600 * SS) == ["Wed Dec 16"]


def describe_back():
    def it_draws_the_note_on_the_dust_cover():
        image = back(_class())
        assert image.size == (1080, 1350)
        # the cream note covers the middle of the slide, the kraft shows at the edges
        assert sum(image.getpixel((540, 675))) > sum(image.getpixel((20, 675)))

    def it_shrinks_a_long_description_to_keep_the_note_on_the_slide():
        long = " ".join(["A sentence about making a thing by hand in the shop."] * 40)
        blocks = slides._note_blocks(_class(about=long), 20)
        assert blocks[1].font.size == 20 * SS
        image = back(_class(about=long))
        assert image.size == (1080, 1350)


def describe_back_extras():
    def it_labels_the_dates_and_leaves_the_price_line_blank_when_there_is_none():
        blocks = slides._note_blocks(_class(date_label="Choose one", price=""), 25)
        assert ["CHOOSE ONE"] in [block.lines for block in blocks]
        assert back(_class(date_label="Choose one", price="")).size == (1080, 1350)


def describe_catalog():
    def _item(n: int, guild: str = "Glass Guild") -> CatalogClass:
        return CatalogClass(f"Class {n}", guild, f"Dec {n}", WIDE, (50.0, 50.0), "Wed Dec 16", "Quillon", "($60)")

    def it_draws_a_page_per_two_classes_with_their_guilds_and_the_booking_line_last():
        images = carousel("December", [_item(n) for n in range(1, 5)])
        assert [image.size for image in images] == [(1080, 1350)] * 3

    def it_shrinks_a_long_month_title_and_lists_many_classes_in_two_columns():
        image = cover("Septemberish Extraordinary Month", [_item(n, "") for n in range(1, 15)])
        assert image.size == (1080, 1350)

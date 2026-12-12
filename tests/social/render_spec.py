"""social.render.slides: a class's two slides drawn from the approved December template (Morlock, 2026-12-05).

Pictures are compared by the rules they follow (sizes, line counts, where things land), not pixel for pixel:
the approved look was checked by eye against the December slides when the template was made.
"""

from __future__ import annotations

import pytest
from PIL import Image

from social.render import slides
from social.render.catalog import (
    ART_TOP,
    MIN_LEADER,
    CatalogClass,
    CoverDoesNotFit,
    CoverRow,
    carousel,
    cover,
    cover_layout,
)
from social.render.slides import MEASURE, SS, ClassSlides, back, book_lines, front, taught_by

WIDE = Image.new("RGB", (1600, 900), (40, 120, 200))


def _class(**fields: object) -> ClassSlides:
    base: dict[str, object] = {
        "title": "Make a Cup!",
        "photo": WIDE,
        "when": "Wed Dec 16 · 6 to 7:30 PM",
        "who": "Quillon Marbeck",
        "price": "$60",
        "about": "Hand-build a slab cup and turn it into a mug or a tumbler.",
        "date_lines": ["Wed Dec 16 · 6 to 7:30 PM"],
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


def describe_cover_fit():
    """The cover's list measures every name against its line (#1551, AC7): the January 2027 cover printed long
    names over their dates and into the next column."""

    JANUARY = [
        ("Intro to Knife Making with Glen", "Blacksmiths Guild"),
        ("Quickie Kitty: Sculpt a Scrap Metal Cat", "Metalworkers Guild"),
        ("Blacksmithing 101 with Glen", "Blacksmiths Guild"),
        ("Make a Cup!", "Ceramics Guild"),
        ("Intro to Stained Glass Suncatchers", "Glass Guild"),
        ("Woodturning: Bowls from Green Wood", "Woodworkers & Art Framers Guilds"),
        ("Sushi Set", "Ceramics Guild"),
        ("Welding 101", "Metalworkers Guild"),
    ]

    def _items(names: list[tuple[str, str]], count: int | None = None) -> list[CatalogClass]:
        rows = (names * (count or 1))[: count or len(names)]
        return [
            CatalogClass(title, guild, f"Jan {n + 1}", WIDE, (50.0, 50.0), "Wed Jan 6", "Quillon", "($60)")
            for n, (title, guild) in enumerate(rows)
        ]

    def _assert_nothing_touches(rows: list[CoverRow]) -> None:
        by_column: dict[tuple[float, float], list[CoverRow]] = {}
        for row in rows:
            left, right = row.column
            for line in row.title:
                assert left <= line.left and line.right <= right, line
            end_of_name = (row.guild or row.title[-1]).right
            assert end_of_name < row.leader[0], row
            assert row.leader[1] - row.leader[0] >= MIN_LEADER, row
            assert row.leader[1] < row.date.left and row.date.right <= right, row
            by_column.setdefault(row.column, []).append(row)
        columns = sorted(by_column)
        for before, after in zip(columns, columns[1:], strict=False):
            assert before[1] < after[0]
        for column_rows in by_column.values():
            for above, below in zip(column_rows, column_rows[1:], strict=False):
                assert above.bottom <= below.title[0].top

    def it_fits_the_january_names_with_their_guilds_in_one_column():
        _assert_nothing_touches(cover_layout(_items(JANUARY)))

    def it_shrinks_or_wraps_them_in_two_columns_past_twelve_classes():
        rows = cover_layout(_items(JANUARY, 20))
        assert len({row.column for row in rows}) == 2
        _assert_nothing_touches(rows)
        for row in rows:
            if row.title[0].text.startswith("Quickie Kitty"):
                assert len(row.title) == 2 or row.title[0].size < 21, row
        assert cover("January", _items(JANUARY, 20)).size == (1080, 1350)

    def it_wraps_a_name_too_long_to_shrink_onto_two_lines_and_moves_the_rows_below_down():
        long = ("Advanced Copper Enameling and Champlevé for Jewelers Who Love Color", "Jewelry Guild")
        rows = cover_layout(_items([long, ("Sushi Set", "Ceramics Guild")]))
        _assert_nothing_touches(rows)
        assert len(rows[0].title) == 2 and rows[1].title[0].top >= rows[0].bottom

    def it_refuses_an_absurdly_long_name_rather_than_draw_over_it():
        absurd = ("Glimmerwick " * 30, "Glass Guild")
        with pytest.raises(CoverDoesNotFit, match="too long for its line"):
            cover_layout(_items([absurd]))
        with pytest.raises(CoverDoesNotFit):
            cover("January", _items([absurd]))
        with pytest.raises(CoverDoesNotFit):
            cover_layout(_items([("Supercalifragilisticexpialidociousnessly" * 3, "")]))

    def it_refuses_a_list_that_would_run_into_the_building_at_the_foot():
        long = ("Advanced Copper Enameling and Champlevé for Jewelers Who Love Color", "")
        with pytest.raises(CoverDoesNotFit, match="runs into the building"):
            cover_layout(_items([long], 60))

    def it_steps_a_tall_list_down_a_size_so_no_text_meets_the_building():
        rows = cover_layout(_items(JANUARY, 30))
        _assert_nothing_touches(rows)
        assert max(row.bottom for row in rows) < ART_TOP and rows[0].date.size < 21
        assert cover_layout(_items(JANUARY, 14))[0].date.size == 21


def describe_booking_line():
    """Every slide names the one public booking address, ``BOOK_BASE_URL`` (QC, 2026-12-11: post #20 said
    "Book at members.pastlives.space/classes" while every other channel said classes.pastlives.space)."""

    def it_names_the_classes_site_by_its_host():
        assert book_lines() == ("Book at classes.pastlives.space", "Class sizes are small. Link in bio.")

    def it_follows_the_setting_rather_than_a_typed_address(settings):
        settings.BOOK_BASE_URL = "https://book.example.test/"
        assert book_lines()[0] == "Book at book.example.test"

    def it_is_what_the_class_back_and_the_catalog_page_both_draw(monkeypatch):
        drawn: list[str] = []

        def spy() -> tuple[str, str]:
            drawn.append("asked")
            return ("Book at x", "y")

        monkeypatch.setattr(slides, "book_lines", spy)
        back(_class())
        carousel("December", [CatalogClass("Class 1", "Glass Guild", "Dec 1", WIDE, (50.0, 50.0), "Wed", "Q", "($60)")])
        assert len(drawn) == 2


def describe_instructor_line():
    """The front names the instructor the way the back does (QC, 2026-12-11: "2-session class · ... / Class with
    Erin Horgan Corrales" said "class" twice under a title that already says "with Erin")."""

    def it_reads_taught_by():
        assert taught_by("Erin Horgan Corrales") == "Taught by Erin Horgan Corrales"

    def it_is_the_line_both_slides_draw(monkeypatch):
        asked: list[str] = []

        def spy(who: str) -> str:
            asked.append(who)
            return f"Taught by {who}"

        monkeypatch.setattr(slides, "taught_by", spy)
        front(_class())
        back(_class())
        assert asked == ["Quillon Marbeck", "Quillon Marbeck"]


def describe_title_numerals():
    """QC, 2026-12-11: "101" in a title drew as short old-style figures ("ıoı"). Pillow here has no raqm, so the
    font's ``lnum`` feature can't be asked for; the title font itself must map 0-9 to its lining figures."""

    def _ink_height(text: str, font: object) -> int:
        image = Image.new("L", (2000, 400), 0)
        from PIL import ImageDraw

        ImageDraw.Draw(image).text((20, 300), text, font=font, fill=255, anchor="ls")  # type: ignore[arg-type]
        box = image.getbbox()
        assert box is not None
        return box[3] - box[1]

    @pytest.mark.parametrize("digits", ["101", "0123456789"])
    def it_sets_digits_as_tall_as_capitals(digits: str):
        font = slides._title_font(42)
        assert abs(_ink_height(digits, font) - _ink_height("HIE", font)) <= 2

    def it_is_the_title_font_the_catalog_draws_too():
        from social.render import catalog

        assert catalog._title_font is slides._title_font


def describe_front_facts_fit():
    """QC, 2026-12-11: #19's facts ran to four lines and "($250)" sat on the gold arrow."""

    def it_drops_the_kind_of_class_when_the_dates_line_would_wrap():
        long_when = "2-day class · Jan 9 to 10 or 23 to 24 · 9 AM to 12 PM"
        assert slides._fact_lines(_class(when=long_when, who="Alex Wendt", price="$250")) == [
            "Jan 9 to 10 or 23 to 24 · 9 AM to 12 PM",
            "Taught by Alex Wendt",
            "($250)",
        ]

    def it_keeps_a_dates_line_that_fits_whole():
        when = "4-session class · Mar 2 to 11 · 6 to 9 PM"
        assert slides._fact_lines(_class(when=when))[0] == when

    def it_keeps_the_facts_clear_of_the_arrow():
        image = front(_class(when="2-day class · Jan 9 to 10 or 23 to 24 · 9 AM to 12 PM", price="$250"))
        assert image.size == (1080, 1350)

    def it_refuses_facts_that_cannot_fit_in_three_lines():
        endless = "Mon Jan 4, 11, 18, 25 and Feb 1, 8, 15, 22 and Mar 1, 8, 15, 22, 29 or Tue Jan 5, 12, 19, 26"
        with pytest.raises(slides.SlideDoesNotFit):
            front(_class(when=f"{endless} · {endless} · 6 to 9 PM"))

    def it_refuses_ink_that_reaches_the_arrow(monkeypatch):
        monkeypatch.setattr(slides, "ARROW_TOP", slides.FACTS_TOP + 40)
        with pytest.raises(slides.SlideDoesNotFit):
            front(_class())


def describe_note_widows():
    """QC, 2026-12-11: #27 and #38's backs ended their description on "up." alone on the last line."""

    def _widowed() -> str:
        font = slides._text_font(25)
        inner = (slides.NOTE_W - 2 * slides.NOTE_PAD[1]) * SS
        for n in range(4, 80):
            text = " ".join(["Roll sushi with friends"] * n) + " and get it picked up."
            if len(slides._lines(text, font, 0, inner)[-1].split()) == 1:
                return text
        raise AssertionError("no widowed text found")

    def it_never_leaves_one_word_alone_on_the_last_line():
        about = slides._note_blocks(_class(about=_widowed()), 25)[1]
        assert len(about.lines[-1].split()) >= 2

    def it_leaves_a_text_with_no_widow_wrapped_as_before():
        font = slides._text_font(25)
        inner = (slides.NOTE_W - 2 * slides.NOTE_PAD[1]) * SS
        text = next(
            t
            for t in (" ".join(["Hand-build a slab cup"] * n) for n in range(3, 40))
            if len(slides._lines(t, font, 0, inner)) > 1 and len(slides._lines(t, font, 0, inner)[-1].split()) > 1
        )
        assert slides._note_blocks(_class(about=text), 25)[1].lines == slides._lines(text, font, 0, inner)

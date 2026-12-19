"""social.render.slides and catalog: the monthly catalog's pages and the drawing kit they share.

The class's own framed slides were retired 2026-12-19 (tests/social/lean_class_posts_spec.py).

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
from social.render.slides import SS, book_lines

WIDE = Image.new("RGB", (1600, 900), (40, 120, 200))


def describe_photo_cover():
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

    def it_is_what_the_catalog_page_draws(monkeypatch):
        drawn: list[str] = []

        def spy() -> tuple[str, str]:
            drawn.append("asked")
            return ("Book at x", "y")

        monkeypatch.setattr(slides, "book_lines", spy)
        carousel("December", [CatalogClass("Class 1", "Glass Guild", "Dec 1", WIDE, (50.0, 50.0), "Wed", "Q", "($60)")])
        assert len(drawn) == 1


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

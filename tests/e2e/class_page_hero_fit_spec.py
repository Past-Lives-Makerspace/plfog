"""End-to-end: the class page hero takes its photo's shape, shows all of it, and still fits its content.

The hero's content sits at the bottom of the box. While the box had a fixed height, a long
title or subtitle that wrapped on a phone pushed the category row out of the top, where the
box's overflow cut it off (#563). Now the box takes the photo's shape (``--cp-hero-ratio`` on
the frame, applied by the ``.cp-detail__hero--photo`` sizer), capped at 700px, with the photo
contain fitted so nothing of it is ever clipped, and the box still grows past the photo when
the content needs more. Only a real browser lays the text out and sizes the frame, so this
drives the page at a phone width and at a desktop width: the category row and the byline stay
inside the hero, the photo is never clipped, nothing scrolls sideways, and a class with no
subtitle sits at exactly the photo's height under the cap. Run with ``pytest -m e2e``.
"""

from __future__ import annotations

import io
from datetime import timedelta
from typing import Any
from urllib.parse import urlparse

import pytest
from django.utils import timezone
from PIL import Image
from playwright.sync_api import Page

from classes.factories import ClassOfferingFactory, ClassSessionFactory, InstructorFactory
from classes.models import ClassOffering

WORDED_150 = (
    "Pick Your October Time, Saturday or Sunday, Morning or Evening, Bring a Friend and Leave with a "
    "Finished Leaf Dish of Your Own Design and Fresh Patina"
)
UNBROKEN_150 = ("PickYourOctoberTime" * 8)[:150]
LONG_TITLE = "Forge a Leaf Dish at the Anvil, Then Patina, Polish and Seal It for the Table in One Long Afternoon"
# The photo's height is capped here (max-height on the sizer in cms-public.css).
CAP = 700


def _boxes(page: Page) -> dict[str, Any]:
    return page.evaluate(
        """() => {
          const box = (s) => { const r = document.querySelector(s).getBoundingClientRect();
                               return {top: r.top, bottom: r.bottom, left: r.left, right: r.right,
                                       width: r.width, height: r.height}; };
          const img = document.querySelector('.cp-detail__hero-img');
          return {
            hero: box('.cp-detail__hero'), img: box('.cp-detail__hero-img'),
            row: box('.cp-detail__cat-row'), byline: box('.cp-detail__byline'),
            natural: {width: img.naturalWidth, height: img.naturalHeight},
            fit: getComputedStyle(img).objectFit,
            overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
          };
        }"""
    )


def _photo_height(boxes: dict[str, Any]) -> float:
    """The height the hero takes for its photo alone: the photo's shape at the hero's width, capped."""
    natural = boxes["natural"]
    return min(boxes["hero"]["width"] * natural["height"] / natural["width"], CAP)


def _assert_nothing_clipped(boxes: dict[str, Any]) -> None:
    """The img box fills the hero and the photo is contain fitted, so the whole photo is painted."""
    hero, img, natural = boxes["hero"], boxes["img"], boxes["natural"]
    assert natural["width"] > 0 and natural["height"] > 0
    assert boxes["fit"] == "contain"
    assert (img["top"], img["bottom"], img["left"], img["right"]) == (
        hero["top"],
        hero["bottom"],
        hero["left"],
        hero["right"],
    )


def _open(page: Page, live_server, offering: ClassOffering) -> None:
    page.goto(f"{live_server.url}{offering.public_path}")
    page.wait_for_load_state("networkidle")
    page.evaluate("document.fonts.ready.then(() => true)")
    page.wait_for_function("() => document.querySelector('.cp-detail__hero-img').naturalWidth > 0")


def describe_the_class_page_hero():
    @pytest.mark.parametrize("width", [390, 1366])
    def it_keeps_a_long_title_and_subtitle_inside_the_box(live_server, page: Page, serve_media, settings, width):
        assert len(WORDED_150) == len(UNBROKEN_150) == 150
        cases = [
            ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED, subtitle=WORDED_150),
            ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED, subtitle=UNBROKEN_150),
            ClassOfferingFactory(
                status=ClassOffering.Status.PUBLISHED, title=LONG_TITLE, slug="long-title-hero", subtitle=WORDED_150
            ),
        ]
        settings.PUBLIC_HOSTS = [urlparse(live_server.url).hostname]
        page.set_viewport_size({"width": width, "height": 900})
        for offering in cases:
            _open(page, live_server, offering)
            boxes = _boxes(page)
            hero = boxes["hero"]
            assert boxes["row"]["top"] >= hero["top"], offering.subtitle
            assert boxes["byline"]["bottom"] <= hero["bottom"], offering.subtitle
            # The content may need more than the photo's height; it never gets less.
            assert hero["height"] >= _photo_height(boxes) - 1, offering.subtitle
            _assert_nothing_clipped(boxes)
            assert boxes["overflow"] == 0, offering.subtitle

    @pytest.mark.parametrize("width", [390, 1366])
    def it_takes_the_photos_shape_without_a_subtitle(live_server, page: Page, serve_media, settings, width):
        # The factory's photo is square: a phone frame is as tall as it is wide and the photo
        # paints edge to edge; the 1240px desktop column would be 1240px tall, so the frame
        # hits the cap and the photo is pillarboxed over the backdrop.
        offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED)
        settings.PUBLIC_HOSTS = [urlparse(live_server.url).hostname]
        page.set_viewport_size({"width": width, "height": 900})
        _open(page, live_server, offering)
        boxes = _boxes(page)
        hero, natural = boxes["hero"], boxes["natural"]
        assert natural == {"width": 4, "height": 4}
        assert hero["height"] == pytest.approx(_photo_height(boxes), abs=1)
        if width == 390:
            assert hero["width"] / hero["height"] == pytest.approx(natural["width"] / natural["height"], abs=0.01)
        else:
            assert hero["height"] == CAP
        _assert_nothing_clipped(boxes)
        assert boxes["overflow"] == 0


def _luminance(rgb: tuple[float, ...]) -> float:
    """WCAG relative luminance of an sRGB colour given in 0 to 255 channels."""
    red, green, blue = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in (v / 255 for v in rgb[:3]))
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def _contrast(page: Page, shot: Image.Image, selector: str) -> float:
    """The lowest contrast of ``selector``'s text against any pixel of ``shot`` behind it.

    ``shot`` is the page with the banner's text hidden, so every pixel in the text's own
    lines is background: the photo under the shade, and the pill's fill for a pill.
    """
    text = page.evaluate(
        """(s) => {
          const el = document.querySelector(s);
          const range = document.createRange(); range.selectNodeContents(el);
          return {color: getComputedStyle(el).color.match(/[\\d.]+/g).map(Number),
                  opacity: Number(getComputedStyle(el.closest('.cp-detail__byline') || el).opacity),
                  lines: [...range.getClientRects()].map(r => [r.left, r.top, r.right, r.bottom])};
        }""",
        selector,
    )
    behind: list[tuple[int, int, int]] = []
    for left, top, right, bottom in text["lines"]:
        if right - left > 4 and bottom - top > 4:
            line = shot.crop((round(left) + 1, round(top) + 1, round(right) - 1, round(bottom) - 1))
            behind += [colour for _count, colour in line.getcolors(maxcolors=line.width * line.height)]
    assert behind, selector
    worst = max(behind, key=_luminance)
    ink = tuple(c * text["opacity"] + b * (1 - text["opacity"]) for c, b in zip(text["color"], worst))
    return (_luminance(ink) + 0.05) / (_luminance(worst) + 0.05)


def describe_the_banner_text_over_a_white_photo():
    # #1851: over a light photo the date pill measured 2.1 and the title 3.1.
    @pytest.mark.parametrize("width", [390, 1366])
    @pytest.mark.parametrize("title", ["Leaf Dish", LONG_TITLE])
    def it_reads_on_every_line_and_leaves_the_photo_above_clear(
        live_server, page: Page, serve_media, settings, width, title
    ):
        offering = ClassOfferingFactory(
            status=ClassOffering.Status.PUBLISHED,
            title=title,
            slug="white-banner",
            subtitle="Bring a friend",
            instructor=InstructorFactory(instructor_slug="banner-teacher"),
            image__width=1200,
            image__height=1040,
            image__color="white",
        )
        ClassSessionFactory(class_offering=offering, starts_at=timezone.now() + timedelta(days=30))
        settings.PUBLIC_HOSTS = [urlparse(live_server.url).hostname]
        page.set_viewport_size({"width": width, "height": 1200})
        _open(page, live_server, offering)
        # One shot with the text hidden, then the text back for its colours. A link's colour
        # transition would leave its text half drawn.
        page.add_style_tag(content="* { transition: none !important; }")
        hide = page.add_style_tag(
            content=".cp-detail__hero-content * { color: transparent !important; text-shadow: none !important; }"
            " .cp-detail__hero-content img { visibility: hidden !important; }"
        )
        shot = Image.open(io.BytesIO(page.screenshot())).convert("RGB")
        hide.evaluate("el => el.remove()")

        assert _contrast(page, shot, ".cp-detail__next-pill") >= 4.5
        assert _contrast(page, shot, ".cp-detail__title") >= 3
        assert _contrast(page, shot, ".cp-detail__subtitle") >= 4.5
        assert _contrast(page, shot, ".cp-detail__byline") >= 4.5
        assert _contrast(page, shot, ".cp-detail__byline a") >= 4.5
        if width == 1366:
            hero = _boxes(page)["hero"]
            assert shot.getpixel((round((hero["left"] + hero["right"]) / 2), round(hero["top"]) + 40)) == (
                255,
                255,
                255,
            )

"""A class's Instagram post is drawn in the house layout, the design live on Instagram since 2026-12-16.

Morlock, 2026-12-19: "I no longer want the thing to automatically frame stuff", and "create a standard for the
placement of the stuff" (plm org/marketing/channels/instagram/class-post-standard.md, qc-standards §3.12, §5.9).
"""

from __future__ import annotations

import datetime
import io
from pathlib import Path
from typing import Any

import pytest
from django.utils import timezone
from PIL import Image, ImageDraw

from classes.factories import ClassOfferingFactory, ClassSessionFactory
from classes.models import ClassOffering
from social import class_posts
from social.class_posts import Run, cover_dates, cover_line, cover_title
from social.models import Asset, FileSpec, Submission
from social.render import class_cover

TZ = timezone.get_current_timezone()
D = datetime.date
RENDER = Path(class_posts.__file__).parent / "render"


class _Bucket:
    """Stands in for R2 and keeps what was put, so a spec can look at the picture."""

    def __init__(self) -> None:
        self.bodies: dict[str, bytes] = {}

    def put_object(self, **kwargs: Any) -> None:
        self.bodies[kwargs["Key"]] = kwargs["Body"]

    def head_object(self, **kwargs: Any) -> dict[str, int]:
        return {"ContentLength": len(self.bodies[kwargs["Key"]])}

    def generate_presigned_url(self, *args: Any, **kwargs: Any) -> str:
        return "https://r2.invalid/signed"


@pytest.fixture
def bucket(r2, monkeypatch) -> _Bucket:
    from social import uploads

    fake = _Bucket()
    monkeypatch.setattr(uploads, "client", lambda: fake)
    return fake


def _day(days: int = 70) -> datetime.date:
    return (timezone.localdate().replace(day=1) + datetime.timedelta(days=days)).replace(day=10)


def _published(days: list[datetime.date], title: str = "Make Two Mugs with Erin", **fields: Any) -> ClassOffering:
    offering = ClassOfferingFactory(title=title, price_cents=15000, **fields)
    for day in days:
        start = datetime.datetime.combine(day, datetime.time(10), tzinfo=TZ)
        ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + datetime.timedelta(hours=2))
    ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.PUBLISHED)
    offering.refresh_from_db()
    return offering


def _picture(bucket: _Bucket, asset: Asset) -> Image.Image:
    return Image.open(io.BytesIO(bucket.bodies[asset.key])).convert("RGB")


@pytest.mark.django_db
def describe_a_filed_class_post():
    def it_is_one_four_by_five_picture_with_the_house_block(bucket):
        day = _day()
        offering = _published([day])
        assert class_posts.file_class_post(offering.class_record_id, day.year, day.month) == "filed"
        post = Submission.objects.get()
        assets = list(post.assets.order_by("position"))
        assert [a.original_name for a in assets] == ["make-two-mugs-with-erin.png"]
        picture = _picture(bucket, assets[0])
        assert picture.size == (1080, 1350)
        # The words sit in the fixed block: something is drawn at the CLASS label's place, nothing at the top.
        label = picture.crop((72, class_cover.LABEL_TOP, 200, class_cover.LABEL_TOP + 30))
        assert label.getextrema() != ((0, 0), (0, 0), (255, 255)) and len(set(label.getdata())) > 2
        assert "$150" in post.caption

    def it_replaces_an_old_framed_post_with_the_one_picture(bucket):
        day = _day()
        offering = _published([day])
        class_posts.file_class_post(offering.class_record_id, day.year, day.month)
        post = Submission.objects.get()
        # A post filed by the old renderer had a second slide, the kraft note.
        Asset.for_spec(post, 1, FileSpec("make-two-mugs-with-erin-2.png", "image/png", 10), Asset.Kind.PHOTO).save()
        assert class_posts.file_class_post(offering.class_record_id, day.year, day.month) == "updated"
        assert [a.original_name for a in post.assets.order_by("position")] == ["make-two-mugs-with-erin.png"]

    def it_dates_the_cover_by_the_runs_people_can_still_book(bucket):
        first, second = _day(70), _day(100)
        full = _published([first])
        open_run = _published([second], class_record=full.class_record, slug="make-two-mugs-feb")
        ClassOffering.objects.filter(pk=full.pk).update(capacity=0)
        post = class_posts.class_post(full.class_record, first.year, first.month)
        assert post is not None
        assert cover_line(post.bookable(), post.cost) == f"{second:%a %b} {second.day} · $150"
        assert open_run.pk != full.pk

    def it_falls_back_to_the_posts_own_runs_when_none_can_be_booked(bucket):
        day = _day()
        offering = _published([day])
        ClassOffering.objects.filter(pk=offering.pk).update(capacity=0)
        post = class_posts.class_post(offering.class_record, day.year, day.month)
        assert post is not None and post.bookable() == []
        class_posts.file_class_post(offering.class_record_id, day.year, day.month)
        assert Submission.objects.get().assets.count() == 1

    def it_uses_the_classes_chosen_square_and_the_whole_photo_when_it_no_longer_fits(bucket):
        from classes.models import ClassRecord

        day = _day()
        offering = _published([day])  # a 4 x 4 photo
        record = ClassRecord.objects.filter(pk=offering.class_record_id)
        record.update(square_crop_x=0, square_crop_y=0, square_crop_size=2)
        post = class_posts.class_post(offering.class_record, day.year, day.month)
        assert post is not None and post.cover().size == (1080, 1350)
        record.update(square_crop_size=500)
        post = class_posts.class_post(ClassRecord.objects.get(pk=offering.class_record_id), day.year, day.month)
        assert post is not None and post.cover().size == (1080, 1350)


def describe_the_words():
    def it_takes_the_teacher_off_the_title_because_the_next_line_names_them():
        assert cover_title("Make Two Mugs with Erin") == "Make Two Mugs"
        assert cover_title("Intro to Stained Glass with Cait") == "Intro to Stained Glass"
        assert cover_title("Blacksmithing 101 w/ Glen") == "Blacksmithing 101"
        assert cover_title("Quickie Kitty: Sculpt a Scrap Metal Cat") == "Quickie Kitty"
        assert cover_title("Cutting Board Class with Alex") == "Cutting Board"
        assert cover_title(": Odd") == ": Odd"
        assert cover_title("Make a Cup!") == "Make a Cup!"

    def it_dates_runs_the_way_the_standard_shows():
        assert cover_dates([Run((D(2027, 1, 13),), "")]) == "Wed Jan 13"
        singles = [Run((D(2027, 1, 2),), ""), Run((D(2027, 1, 12),), ""), Run((D(2027, 1, 31),), "")]
        assert cover_dates(singles) == "Jan 2, Jan 12 or Jan 31"
        pairs = [Run((D(2027, 1, 23), D(2027, 1, 24)), ""), Run((D(2027, 2, 6), D(2027, 2, 7)), "")]
        assert cover_dates(pairs) == "Jan 23 & 24 or Feb 6 & 7"
        mugs = [Run((D(2027, 1, 9), D(2027, 1, 23)), ""), Run((D(2027, 2, 13), D(2027, 2, 27)), "")]
        assert cover_dates(mugs) == "Jan 9 & 23 or Feb 13 & 27"
        assert cover_dates([Run((D(2027, 1, 30), D(2027, 2, 6)), "")]) == "Jan 30 & Feb 6"
        assert cover_dates([Run((D(2027, 1, 1), D(2027, 1, 8), D(2027, 1, 15)), "")]) == "Jan 1, 8 & 15"

    def it_ends_with_the_price_and_says_starts_when_every_date_wont_fit():
        assert cover_line([Run((D(2027, 1, 13),), "")], "$185") == "Wed Jan 13 · $185"
        many = [Run((D(2027, 1, 1) + datetime.timedelta(days=3 * i),), "") for i in range(20)]
        assert cover_line(many, "$65") == "Starts Fri Jan 1 · $65"
        framing = [
            Run((d, d + datetime.timedelta(days=7), d + datetime.timedelta(days=14)), "")
            for d in (D(2027, 1, 6), D(2027, 1, 7), D(2027, 1, 27), D(2027, 1, 28))
        ]
        assert cover_line(framing, "$250") == "Starts Jan 6, 7, 27 or 28 · $250"
        assert cover_line(framing[:1] * 1 + [Run(tuple(D(2027, 3, n) for n in range(1, 30)), "")], "$9").startswith(
            "Starts"
        )


def describe_the_photo():
    def it_cuts_a_photo_with_a_busy_bottom_edge_to_four_by_five_around_the_focal_point():
        photo = Image.new("RGB", (1600, 900), "white")
        draw = ImageDraw.Draw(photo)
        draw.rectangle((500, 600, 1100, 900), fill="black")  # the piece runs into the bottom edge
        draw.rectangle((1300, 0, 1600, 500), fill="red")
        right = class_cover.compose(photo, (1.0, 0.5))
        assert right.size == (1080, 1350) and right.getpixel((1070, 300)) == (255, 0, 0)
        assert class_cover.compose(photo, (0.0, 0.5)).getpixel((1070, 300)) == (255, 255, 255)

    def it_keeps_a_wide_photo_with_a_plain_bottom_whole_and_continues_its_backdrop_down():
        photo = Image.new("RGB", (1600, 900), (200, 200, 195))
        draw = ImageDraw.Draw(photo)
        draw.rectangle((0, 300, 40, 500), fill="red")  # the piece reaches both side edges
        draw.rectangle((1560, 300, 1600, 500), fill="red")
        canvas = class_cover.compose(photo, (0.5, 0.5))
        assert canvas.size == (1080, 1350)
        assert canvas.getpixel((5, 270))[0] > 200 and canvas.getpixel((1074, 270))[0] > 200
        # Below the photo the backdrop carries on in its own tone: no flat panel of another colour.
        below = canvas.getpixel((540, 1300))
        assert all(abs(a - b) <= 3 for a, b in zip(below, (200, 200, 195), strict=True))

    def it_continues_the_backdrop_as_one_soft_surface_not_a_stripe_per_column():
        # QC 2026-12-19: a stretched edge row ran a board's grain and a sculpture's base down the post as stripes.
        photo = Image.new("RGB", (1600, 900), (200, 200, 195))
        draw = ImageDraw.Draw(photo)
        for x in range(0, 1600, 8):  # fine grain in the bottom rows: plain once blurred, stripes if stretched
            draw.line((x, 880, x, 900), fill=(185, 185, 180))
        canvas = class_cover.compose(photo, (0.5, 0.5))
        row = [canvas.getpixel((x, 1200))[0] for x in range(0, 1080)]
        assert max(abs(a - b) for a, b in zip(row, row[1:], strict=False)) <= 1

    def it_cuts_a_photo_already_four_by_five_or_taller():
        tall = Image.new("RGB", (800, 1200), "blue")
        ImageDraw.Draw(tall).rectangle((0, 0, 800, 100), fill="red")
        assert class_cover.compose(tall, (0.5, 0.0)).getpixel((540, 5)) == (255, 0, 0)

    def it_treats_grain_as_backdrop_but_not_the_piece():
        grain = Image.new("RGB", (1080, 12), (120, 110, 100))
        for x in range(0, 1080, 2):
            ImageDraw.Draw(grain).line((x, 0, x, 12), fill=(150, 140, 130))
        assert class_cover._plain(grain)
        piece = Image.new("RGB", (1080, 12), (230, 230, 230))
        ImageDraw.Draw(piece).rectangle((300, 0, 700, 12), fill=(20, 20, 20))
        assert not class_cover._plain(piece)

    def it_picks_light_words_for_a_light_plain_backdrop_and_dark_otherwise():
        assert class_cover.mode_for(Image.new("RGB", (1080, 1350), (186, 181, 177))) == "light"
        assert class_cover.mode_for(Image.new("RGB", (1080, 1350), (40, 40, 40))) == "dark"
        busy = Image.new("RGB", (1080, 1350), "white")
        for x in range(0, 1080, 20):
            ImageDraw.Draw(busy).rectangle((x, 0, x + 9, 1350), fill="black")
        assert class_cover.mode_for(busy) == "dark"

    def _every_line_reads(image: Image.Image, background: Image.Image, mode: str) -> bool:
        return class_cover._reads(background, mode, class_cover._lines("Glimmer", "Ben", "Wed Jan 13 · $65"))

    def it_keeps_the_live_fade_where_the_block_already_reads():
        dark = Image.new("RGB", (1080, 1350), (60, 60, 60))
        lines = class_cover._lines("Glimmer", "Ben", "Wed Jan 13 · $65")
        live = Image.composite(Image.new("RGB", (1080, 1350), class_cover.NAVY), dark, class_cover._fade())
        assert class_cover._reads(live, "dark", lines)
        assert class_cover.build(dark, "Glimmer", "Ben", "Wed Jan 13 · $65").tobytes() != dark.tobytes()

    def it_deepens_the_fade_only_until_every_line_reaches_three_to_one_on_light_wood():
        # QC 2026-12-19: under the live fade the gold CLASS label nearly vanished on a light board.
        wood = Image.new("RGB", (1080, 1350), (214, 176, 120))
        lines = class_cover._lines("Glimmer", "Ben", "Wed Jan 13 · $65")
        live = Image.composite(Image.new("RGB", (1080, 1350), class_cover.NAVY), wood, class_cover._fade())
        assert not class_cover._reads(live, "dark", lines)
        post = class_cover.build(wood, "Glimmer", "Ben", "Wed Jan 13 · $65")
        label_ground = post.getpixel((300, class_cover.LABEL_TOP + 5))
        assert sum(label_ground) < sum(live.getpixel((300, class_cover.LABEL_TOP + 5)))
        # Still a gradient, not a solid foot: the top of the fade lets the photo through.
        assert post.getpixel((300, 760)) != tuple(class_cover.NAVY)

    def it_keeps_light_words_on_a_backdrop_light_enough_for_them():
        white = Image.new("RGB", (1080, 1350), (230, 230, 225))
        post = class_cover.build(white, "Glimmer", "Ben", "Wed Jan 13 · $65")
        assert post.getpixel((1070, 1340)) == (230, 230, 225)

    def it_turns_a_light_block_dark_when_its_words_would_not_read():
        grey = Image.new("RGB", (1080, 1350), (186, 181, 177))
        assert class_cover.mode_for(grey) == "light"
        post = class_cover.build(grey, "Glimmer", "Ben", "Wed Jan 13 · $65")
        assert post.getpixel((1070, 1340)) != (186, 181, 177)

    def it_keeps_the_deepest_fade_when_nothing_reads(monkeypatch):
        monkeypatch.setattr(class_cover, "MIN_CONTRAST", 99.0)
        post = class_cover.build(Image.new("RGB", (1080, 1350), (40, 40, 40)), "Glimmer", "", "Wed Jan 13 · $65")
        assert post.size == (1080, 1350)

    def it_scores_no_letters_as_nothing_to_read():
        assert class_cover.worst_contrast(Image.new("RGB", (8, 8)), Image.new("L", (8, 8)), (255, 255, 255)) == 99.0

    def it_shrinks_a_long_title_to_the_measure():
        font = class_cover.title_font("UFO Workshop - Introduction to Stained Glass")
        assert font.size < class_cover.TITLE_PX
        assert class_cover.title_font("Glimmer").size == class_cover.TITLE_PX


def describe_the_framed_print_is_gone():
    def it_has_no_front_back_or_class_slides_left_to_call():
        from social.render import slides

        for name in ("front", "back", "ClassSlides", "taught_by"):
            assert not hasattr(slides, name), name
        assert not hasattr(class_posts.ClassPost, "slides")

    def it_no_longer_ships_the_frame_pictures():
        for name in ("front-plate.png", "front-window.png", "front-crest.png", "dust-cover.jpg", "note-sheet.png"):
            assert not (RENDER / "assets" / name).exists(), name
        for name in ("tape-0.png", "tape-1.png"):
            assert not (RENDER / "assets" / name).exists(), name

    def it_ships_the_cover_fonts():
        for name in ("Lato-Regular.ttf", "Lato-Bold.ttf", "Lato-Italic.ttf", "Lato-OFL.txt"):
            assert (RENDER / "fonts" / name).exists(), name

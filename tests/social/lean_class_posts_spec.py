"""A class's Instagram post is its photo, full bleed, with three small lines: never the framed print.

Morlock, 2026-12-19: "I no longer want the thing to automatically frame stuff." qc-standards §3.12 and §3.13.
"""

from __future__ import annotations

import datetime
import importlib.util
import io
from pathlib import Path
from typing import Any

import pytest
from django.utils import timezone
from PIL import Image, ImageChops, ImageDraw

from classes.factories import ClassOfferingFactory, ClassSessionFactory
from classes.models import ClassOffering
from social import class_posts
from social.class_posts import Run, cover_dates
from social.models import Asset, FileSpec, Submission, SubmissionStatusError
from social.render import lean
from tests.membership.factories import MemberFactory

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


def _day() -> datetime.date:
    return (timezone.localdate().replace(day=1) + datetime.timedelta(days=70)).replace(day=10)


def _published(day: datetime.date, **fields: Any) -> ClassOffering:
    offering = ClassOfferingFactory(title="Make a Cup!", price_cents=6000, **fields)
    start = datetime.datetime.combine(day, datetime.time(18), tzinfo=TZ)
    ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + datetime.timedelta(hours=2))
    ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.PUBLISHED)
    offering.refresh_from_db()
    return offering


def _picture(bucket: _Bucket, asset: Asset) -> Image.Image:
    return Image.open(io.BytesIO(bucket.bodies[asset.key])).convert("RGB")


def _near(pixel: tuple[int, ...], color: tuple[int, int, int], slack: int = 12) -> bool:
    return all(abs(a - b) <= slack for a, b in zip(pixel, color, strict=False))


@pytest.mark.django_db
def describe_a_filed_class_post():
    def it_is_one_full_bleed_picture_of_the_class_photo(bucket):
        day = _day()
        offering = _published(day)  # the factory's photo is solid blue
        assert class_posts.file_class_post(offering.class_record_id, day.year, day.month) == "filed"
        post = Submission.objects.get()
        assets = list(post.assets.order_by("position"))
        assert [a.original_name for a in assets] == ["make-a-cup.png"]
        picture = _picture(bucket, assets[0])
        assert picture.size == (1080, 1080)  # the factory's photo is square, and keeps its shape
        # The photo runs to every edge: no cream plate, mat or window around it.
        for corner in [(2, 2), (1077, 2), (2, 1077), (1077, 1077), (540, 2), (2, 540)]:
            assert _near(picture.getpixel(corner), (0, 0, 255)), corner
        assert post.render_error == ""

    def it_replaces_an_old_framed_post_with_the_one_picture(bucket):
        day = _day()
        offering = _published(day)
        class_posts.file_class_post(offering.class_record_id, day.year, day.month)
        post = Submission.objects.get()
        # A post filed by the old renderer had a second slide, the kraft note.
        Asset.for_spec(post, 1, FileSpec("make-a-cup-2.png", "image/png", 10), Asset.Kind.PHOTO).save()
        assert class_posts.file_class_post(offering.class_record_id, day.year, day.month) == "updated"
        assert [a.original_name for a in post.assets.order_by("position")] == ["make-a-cup.png"]

    def it_puts_the_name_dates_and_instructor_on_it_and_the_rest_in_the_caption(bucket):
        day = _day()
        offering = _published(day)
        post = class_posts.class_post(offering.class_record, day.year, day.month)
        assert post is not None
        assert post.cover_lines() == [f"{day:%a %b} {day.day}", f"with {post.who}"]
        class_posts.file_class_post(offering.class_record_id, day.year, day.month)
        assert "$60" in Submission.objects.get().caption


@pytest.mark.django_db
def describe_a_chosen_square_that_no_longer_fits():
    def it_falls_back_to_the_whole_photo(bucket):
        from classes.models import ClassRecord

        day = _day()
        offering = _published(day)  # a 4 x 4 photo
        ClassRecord.objects.filter(pk=offering.class_record_id).update(
            square_crop_x=0, square_crop_y=0, square_crop_size=500
        )
        assert class_posts.file_class_post(offering.class_record_id, day.year, day.month) == "filed"
        picture = _picture(bucket, Submission.objects.get().assets.get())
        assert picture.size == (1080, 1080) and _near(picture.getpixel((2, 2)), (0, 0, 255))


@pytest.mark.django_db
def describe_a_photo_the_words_cannot_read_on():
    def it_files_the_bare_photo_and_holds_it_back_from_schedule(bucket, monkeypatch):
        monkeypatch.setattr(lean, "MIN_CONTRAST", 50.0)
        day = _day()
        offering = _published(day)
        assert class_posts.file_class_post(offering.class_record_id, day.year, day.month) == "filed"
        post = Submission.objects.get()
        assert "Pick another photo" in post.render_error
        picture = _picture(bucket, post.assets.get())
        assert _near(picture.getpixel((540, 540)), (0, 0, 255)) and _near(picture.getpixel((80, 1030)), (0, 0, 255))
        with pytest.raises(SubmissionStatusError):
            post.schedule(timezone.localdate() + datetime.timedelta(days=3), by=MemberFactory())

    def it_clears_the_reason_once_it_draws(bucket, monkeypatch):
        monkeypatch.setattr(lean, "MIN_CONTRAST", 50.0)
        day = _day()
        offering = _published(day)
        class_posts.file_class_post(offering.class_record_id, day.year, day.month)
        monkeypatch.setattr(lean, "MIN_CONTRAST", 3.0)
        assert class_posts.file_class_post(offering.class_record_id, day.year, day.month) == "updated"
        assert Submission.objects.get().render_error == ""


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
        for name in ("Lato-Semibold.ttf", "Lato-Regular.ttf", "Lato-OFL.txt"):
            assert (RENDER / "fonts" / name).exists(), name
        assert importlib.util.find_spec("social.render.lean") is not None


def describe_cover_dates():
    def it_reads_short():
        assert cover_dates([Run((D(2026, 12, 16),), "6 to 7:30 PM")]) == "Wed Dec 16"
        assert cover_dates([Run((D(2026, 12, 12),), ""), Run((D(2026, 12, 19),), "")]) == "Dec 12 or 19"
        assert cover_dates([Run((D(2026, 12, 30),), ""), Run((D(2027, 1, 6),), "")]) == "Dec 30 or Jan 6"
        assert cover_dates([Run((D(2027, 1, 9), D(2027, 1, 23)), "")]) == "Jan 9 & 23"
        assert cover_dates([Run((D(2027, 1, 1), D(2027, 1, 8), D(2027, 1, 15)), "")]) == "Jan 1, 8 & 15"
        three = [Run((D(2026, 12, 12),), ""), Run((D(2026, 12, 19),), ""), Run((D(2026, 12, 26),), "")]
        assert cover_dates(three) == "Dec 12, 19 or 26"
        assert cover_dates([Run((D(2027, 1, 30), D(2027, 2, 6)), "")]) == "Jan 30 & Feb 6"
        four = (D(2027, 1, 6), D(2027, 1, 13), D(2027, 1, 20), D(2027, 1, 27))
        assert cover_dates([Run(four, "")]) == "starts Wed Jan 6"
        two = [Run((D(2027, 1, 9), D(2027, 1, 10)), ""), Run((D(2027, 1, 23), D(2027, 1, 24)), "")]
        assert cover_dates(two) == "starts Jan 9 or 23"


def describe_the_cover():
    def _striped(stripe_x: int) -> Image.Image:
        """A light wall with one dark strip, like the wood strip in the framing room photo."""
        image = Image.new("RGB", (1080, 1350), (210, 210, 205))
        ImageDraw.Draw(image).rectangle((stripe_x, 0, stripe_x + 30, 1350), fill=(30, 25, 20))
        return image

    def it_judges_each_tile_not_the_box_mean():
        # QC 2026-12-16: a dark strip inside a light box averaged away, and black ink vanished on it.
        background = Image.new("RGB", (200, 60), (210, 210, 205))
        ImageDraw.Draw(background).rectangle((20, 0, 50, 60), fill=(30, 25, 20))
        letters = Image.new("L", background.size, 0)
        ImageDraw.Draw(letters).rectangle((10, 10, 190, 50), fill=255)
        assert lean.worst_contrast(background, letters, (20, 20, 20)) < lean.MIN_CONTRAST

    def it_sets_the_words_where_they_read_and_leaves_the_rest_of_the_photo_alone():
        photo = _striped(lean.MARGIN + 60)
        out = lean.cover(photo, "Picture Framing", ["Jan 6 & 7", "with Ben"])
        assert out.size == photo.size
        box = ImageChops.difference(out, photo).getbbox()
        assert box is not None
        # Small: the words and their halo take a corner, not the photo.
        assert (box[2] - box[0]) * (box[3] - box[1]) < 0.12 * 1080 * 1350

    def it_refuses_rather_than_draw_words_that_do_not_read(monkeypatch):
        monkeypatch.setattr(lean, "MIN_CONTRAST", 50.0)
        with pytest.raises(lean.CoverDoesNotFit):
            lean.cover(_striped(400), "Picture Framing", ["Jan 6 & 7"])

    def it_searches_the_whole_photo_when_no_corner_reads():
        # A black and white check everywhere (no ink reads on it) but one plain light patch mid photo: only
        # the search finds the patch, and dark ink goes there.
        photo = Image.new("RGB", (1080, 1350), "black")
        draw = ImageDraw.Draw(photo)
        for y in range(0, 1350, 16):
            for x in range(16 * (y // 16 % 2), 1080, 32):
                draw.rectangle((x, y, x + 15, y + 15), fill="white")
        draw.rectangle((200, 500, 900, 800), fill=(235, 235, 230))
        out = lean.cover(photo, "Glimmer", ["Jan 6"])
        assert out.crop((0, 0, 1080, 480)).tobytes() == photo.crop((0, 0, 1080, 480)).tobytes()
        inked = [out.getpixel((x, y)) for x in range(200, 900, 2) for y in range(500, 800, 2)]
        assert any(p[0] < 60 for p in inked)

    def it_keeps_a_photo_in_its_own_shape():
        photo = Image.new("RGB", (1600, 1000), "white")
        ImageDraw.Draw(photo).rectangle((0, 0, 40, 1000), fill="red")
        ImageDraw.Draw(photo).rectangle((1560, 0, 1600, 1000), fill="red")
        shown = lean.frame(photo, (800, 500))
        assert shown.size == (1080, 675)
        # Both ends of the work are still there: nothing was cut to a template shape.
        assert shown.getpixel((5, 300)) == (255, 0, 0) and shown.getpixel((1074, 300)) == (255, 0, 0)

    def it_trims_only_past_instagrams_limits_around_the_centre_of_interest():
        wide = Image.new("RGB", (3000, 1000), "white")
        ImageDraw.Draw(wide).rectangle((2500, 0, 3000, 1000), fill="red")
        right = lean.frame(wide, (2700, 500))
        assert right.size == (1080, round(1080 / 1.91)) and right.getpixel((1070, 200)) == (255, 0, 0)
        assert lean.frame(wide, (300, 500)).getpixel((1070, 200)) == (255, 255, 255)
        tall = lean.frame(Image.new("RGB", (1000, 3000), "white"), (500, 1500))
        assert tall.size == (1080, 1350)

    def it_uses_a_chosen_square_exactly():
        photo = Image.new("RGB", (2000, 2000), "white")
        ImageDraw.Draw(photo).rectangle((800, 800, 1199, 1199), fill="red")
        square = lean.frame(photo, (1000, 1000), (800, 800, 400))
        assert square.size == (1080, 1080) and square.getpixel((5, 5)) == square.getpixel((1074, 1074)) == (255, 0, 0)

    def it_lets_the_words_use_the_full_width_of_a_landscape_photo():
        out = lean.cover(Image.new("RGB", (1080, 565), (40, 40, 40)), "Intro to Knife Making with Glen", ["Jan 5"])
        assert out.size == (1080, 565)

    def _no_fit(image: Image.Image) -> bool:
        try:
            lean.cover(image, "Glimmer Forge Class", ["Jan 6", "with Ben"])
        except lean.CoverDoesNotFit:
            return True
        return False

    def it_tries_a_square_then_a_four_by_five_when_a_wide_photo_has_nowhere_calm():
        # A check everywhere (nothing reads on it) except one plain upright band: too narrow for the words at the
        # photo's own landscape shape, wide enough once a taller cut shows it larger.
        photo = Image.new("RGB", (2000, 1000), "black")
        draw = ImageDraw.Draw(photo)
        for y in range(0, 1000, 64):
            for x in range(64 * (y // 64 % 2), 2000, 128):
                draw.rectangle((x, y, x + 63, y + 63), fill="white")
        draw.rectangle((750, 0, 1250, 1000), fill=(30, 30, 30))
        assert lean.CoverDoesNotFit and _no_fit(lean.frame(photo, (1000, 500)))
        picture, problem = lean.post(photo, (1000, 500), None, "Glimmer Forge Class", ["Jan 6", "with Ben"])
        assert problem == "" and picture.width / picture.height < 1.5

    def it_uses_a_chosen_square_alone_and_says_why_when_it_will_not_read(monkeypatch):
        monkeypatch.setattr(lean, "MIN_CONTRAST", 50.0)
        picture, problem = lean.post(
            Image.new("RGB", (900, 600), "gray"), (450, 300), (0, 0, 600), "Glimmer", ["Jan 6"]
        )
        assert picture.size == (1080, 1080) and "Pick another photo" in problem

    def it_scores_no_letters_as_nothing_to_read():
        empty = Image.new("L", (40, 40), 0)
        assert lean.worst_contrast(Image.new("RGB", (40, 40)), empty, (255, 255, 255)) == 99.0

    def it_finds_no_place_on_a_photo_smaller_than_the_words():
        assert lean._candidates(Image.new("RGB", (100, 100)), *lean._layout("Glimmer Forge", ["Jan 6"])) == []

"""A class's best square photo and Edit Layout (Morlock, 2026-12-05).

The class keeps which photo and the square cut from it (ClassRecord.set_square_photo); its post, its
catalog page and its flier use that square (social.class_posts); the team sets it from a class post on
the Content Calendar (social.team_views.layout). Factory photos are 4 × 4 pixels, so squares are small.
Names are factory strings no changelog could contain (STANDARDS.md section 8).
"""

from __future__ import annotations

import dataclasses
import datetime
import io
from typing import Any

import pytest
from django.contrib.messages import get_messages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from classes.factories import ClassImageFactory, ClassOfferingFactory, ClassSessionFactory
from classes.models import ClassImage, ClassOffering, oriented_size
from membership.models import AdminCapability, Member
from social import class_posts
from social.models import Submission
from tests.membership.factories import MemberFactory
from tests.social.conftest import signed_in

pytestmark = pytest.mark.django_db

TZ = timezone.get_current_timezone()


class _Bucket:
    """Stands in for R2: remembers what was put, sends nothing."""

    def __init__(self) -> None:
        self.sizes: dict[str, int] = {}

    def put_object(self, **kwargs: Any) -> None:
        self.sizes[kwargs["Key"]] = len(kwargs["Body"])

    def head_object(self, **kwargs: Any) -> dict[str, int]:
        return {"ContentLength": self.sizes[kwargs["Key"]]}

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
    offering = ClassOfferingFactory(title="Glimmerwick Torchcraft", price_cents=6000, **fields)
    start = datetime.datetime.combine(day, datetime.time(18), tzinfo=TZ)
    ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + datetime.timedelta(hours=2))
    ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.PUBLISHED)
    offering.refresh_from_db()
    return offering


def _photo(width: int, height: int, color: str = "green") -> SimpleUploadedFile:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buffer, format="PNG")
    return SimpleUploadedFile("pebblecrest.png", buffer.getvalue(), content_type="image/png")


def _manager() -> Member:
    member: Member = MemberFactory(full_legal_name="Orrin Fallowmere")
    member.admin_capabilities.create(capability=AdminCapability.Capability.SOCIAL_MEDIA_MANAGER)
    return member


def describe_the_class_choice():
    def it_saves_a_square_on_the_banner_and_reads_it_back():
        record = ClassOfferingFactory().class_record
        assert record.square_box is None
        record.set_square_photo(None, 1, 0, 3)
        record.refresh_from_db()
        assert (record.square_photo, record.square_box) == (None, (1, 0, 3))

    def it_saves_a_square_on_one_of_its_gallery_photos():
        offering = ClassOfferingFactory()
        image = ClassImageFactory(class_offering=offering)
        record = offering.class_record
        assert image in record.square_photo_choices()
        record.set_square_photo(image, 0, 0, 4)
        record.refresh_from_db()
        assert record.square_photo == image

    def it_refuses_another_class_photo_a_square_off_the_edge_and_a_class_with_no_banner():
        record = ClassOfferingFactory().class_record
        stranger = ClassImageFactory()
        with pytest.raises(ValueError, match="another class"):
            record.set_square_photo(stranger, 0, 0, 2)
        with pytest.raises(ValueError, match="inside the photo"):
            record.set_square_photo(None, 2, 2, 3)
        with pytest.raises(ValueError, match="inside the photo"):
            record.set_square_photo(None, 0, 0, 0)
        bare = ClassOfferingFactory(image="").class_record
        with pytest.raises(ValueError, match="no photo"):
            bare.set_square_photo(None, 0, 0, 1)

    def it_says_so_when_a_photo_cannot_be_read():
        offering = ClassOfferingFactory()
        offering.image.save("broken.png", SimpleUploadedFile("broken.png", b"not a picture"), save=False)
        with pytest.raises(ValueError, match="could not be read"):
            oriented_size(offering.image)


def describe_the_post_photo():
    def it_cuts_the_post_photo_to_the_square_and_ignores_one_that_no_longer_fits():
        offering = _published(_day())
        record = offering.class_record
        record.set_square_photo(None, 1, 1, 2)
        post = class_posts.class_post(record, _day().year, _day().month)
        assert post is not None and post.square == (1, 1, 2)
        assert post.photo().size == (2, 2)
        record.square_crop_size = 9
        post = class_posts.class_post(record, _day().year, _day().month)
        assert post is not None and post.photo().size == (4, 4)

    def it_keeps_a_large_photo_no_bigger_than_any_picture_needs():
        # A month's newsletter and catalog hold every class's photo at once (2026-12-10, out of memory).
        offering = _published(_day())
        image = ClassImageFactory(class_offering=offering, image=_photo(1600, 1067))
        offering.class_record.set_square_photo(image, 0, 0, 1067)
        post = class_posts.class_post(offering.class_record, _day().year, _day().month)
        assert post is not None and post.photo().size == (class_posts.PHOTO_SHORT_SIDE,) * 2
        post = dataclasses.replace(post, square=None)
        assert post.photo().size == (1248, class_posts.PHOTO_SHORT_SIDE)

    def it_cuts_the_same_square_from_a_banner_decoded_at_half_its_size():
        buffer = io.BytesIO()
        two_tone = Image.new("RGB", (2400, 1800), "red")
        two_tone.paste((0, 0, 255), (1200, 0, 2400, 1800))
        two_tone.save(buffer, format="JPEG")
        banner = SimpleUploadedFile("pebblecrest.jpg", buffer.getvalue(), content_type="image/jpeg")
        offering = _published(_day(), image=banner)
        offering.class_record.set_square_photo(None, 700, 0, 1700)
        post = class_posts.class_post(offering.class_record, _day().year, _day().month)
        assert post is not None
        cut = post.photo()
        assert cut.size == (class_posts.PHOTO_SHORT_SIDE,) * 2
        # The square starts 500px left of the seam: 500 of its 1700px (245 of 832) are red, the rest blue.
        assert cut.getpixel((40, 400))[0] > 200 and cut.getpixel((40, 400))[2] < 60
        assert cut.getpixel((600, 400))[2] > 200 and cut.getpixel((600, 400))[0] < 60
        assert cut.getpixel((236, 400))[2] < 60 and cut.getpixel((254, 400))[2] > 200

    def it_never_decodes_a_small_square_below_the_bound():
        offering = _published(_day(), image=_photo(2400, 1800))
        offering.class_record.set_square_photo(None, 0, 0, 700)
        post = class_posts.class_post(offering.class_record, _day().year, _day().month)
        assert post is not None and post.photo().size == (700, 700)

    def it_takes_the_photo_from_the_gallery_or_the_newest_banner():
        offering = _published(_day())
        record = offering.class_record
        image = ClassImageFactory(class_offering=offering, image=_photo(10, 6))
        record.set_square_photo(image, 2, 0, 6)
        post = class_posts.class_post(record, _day().year, _day().month)
        assert post is not None and post.photo_field == record.square_photo.image and post.photo().size == (6, 6)
        record.set_square_photo(None, 0, 0, 2)
        post = class_posts.class_post(record, _day().year, _day().month)
        assert post is not None and post.photo_field == record.square_banner_run().image

    def it_falls_back_to_the_lead_run_when_no_run_has_a_banner_any_more():
        offering = _published(_day())
        record = offering.class_record
        record.set_square_photo(None, 0, 0, 2)
        ClassOffering.objects.filter(pk=offering.pk).update(image="")
        lead = ClassOffering.objects.get(pk=offering.pk)
        record.refresh_from_db()
        assert class_posts._square_source(record, lead) == (lead.image, None)

    def it_redraws_the_post_now_and_queues_the_rest(bucket, monkeypatch, django_capture_on_commit_callbacks):
        from social import tasks

        offering = _published(_day())
        refreshed: list[int] = []
        monkeypatch.setattr(tasks, "_refresh_class", refreshed.append)
        [key] = class_posts.keys_for(offering.class_record_id)
        with django_capture_on_commit_callbacks(execute=True):
            outcome = class_posts.redraw_for_square(offering.class_record_id, key)
        assert outcome == "filed"
        assert refreshed == [offering.class_record_id]
        assert not Submission.objects.filter(plan_kind=Submission.PlanKind.CATALOG).exists()  # built on a button


def describe_edit_layout():
    @pytest.fixture
    def post(bucket) -> Submission:
        offering = _published(_day())
        class_posts.file_class_post(offering.class_record_id, _day().year, _day().month)
        return Submission.objects.get(plan_kind=Submission.PlanKind.SINGLE)

    def it_offers_edit_layout_on_a_class_post_to_the_team_only(client, post):
        here = reverse("social:post", kwargs={"pk": post.pk})
        client = signed_in(_manager())
        assert b"data-social-edit-layout" in client.get(here).content
        Submission.objects.filter(pk=post.pk).update(status=Submission.Status.POSTED)
        assert b"data-social-edit-layout" not in client.get(here).content

    def it_shows_the_banner_and_gallery_photos_with_the_saved_square(client, post):
        ClassImageFactory(class_offering=post.class_offering, alt_text="Lanternfold beads")
        post.class_offering.class_record.set_square_photo(None, 0, 1, 3)
        client = signed_in(_manager())
        response = client.get(reverse("social:layout", kwargs={"pk": post.pk}))
        assert response.status_code == 200
        labels = [p["label"] for p in response.context["photos"]]
        assert labels[0] == "Banner photo" and "Lanternfold beads" in labels
        assert response.context["box"] == {"x": 0, "y": 1, "size": 3}
        assert response.context["chosen"] == "banner"
        assert response.context["chosen_url"] == response.context["photos"][0]["url"]

    def it_opens_on_the_first_photo_when_the_chosen_one_is_gone(client, post):
        image = ClassImageFactory(class_offering=post.class_offering)
        post.class_offering.class_record.set_square_photo(None, 0, 0, 2)
        ClassOffering.objects.filter(pk=post.class_offering_id).update(image="")
        client = signed_in(_manager())
        response = client.get(reverse("social:layout", kwargs={"pk": post.pk}))
        assert response.context["chosen"] == "banner"
        assert response.context["chosen_url"] == response.context["photos"][0]["url"]
        assert image.image.url in [p["url"] for p in response.context["photos"]]

    def it_puts_the_real_dates_instructor_and_price_under_the_framed_slide(client, post):
        client = signed_in(_manager())
        url = reverse("social:layout", kwargs={"pk": post.pk})
        facts = client.get(url).context["slide_facts"]
        assert facts[1].startswith("Taught by ") and facts[2] == "($60)"
        ClassOffering.objects.filter(pk=post.class_offering_id).update(status=ClassOffering.Status.CANCELLED)
        assert client.get(url).context["slide_facts"] == []

    def it_keeps_everyone_else_out(client, post):
        client = signed_in(MemberFactory(full_legal_name="Pellam Quarrystone"))
        assert client.get(reverse("social:layout", kwargs={"pk": post.pk})).status_code == 403

    def it_saves_the_square_redraws_and_goes_back_to_the_post(client, post):
        image = ClassImageFactory(class_offering=post.class_offering)
        client = signed_in(_manager())
        url = reverse("social:layout", kwargs={"pk": post.pk})
        response = client.post(url, {"photo": str(image.pk), "x": "0", "y": "0", "size": "4"})
        assert response.status_code == 302 and response["Location"] == reverse("social:post", kwargs={"pk": post.pk})
        record = post.class_offering.class_record
        record.refresh_from_db()
        assert (record.square_photo, record.square_box) == (image, (0, 0, 4))
        assert "Layout saved." in [str(m) for m in get_messages(response.wsgi_request)][0]

    def it_says_what_is_wrong_and_stays_on_the_page(client, post):
        client = signed_in(_manager())
        url = reverse("social:layout", kwargs={"pk": post.pk})
        response = client.post(url, {"photo": "999999", "x": "0", "y": "0", "size": "2"})
        assert response.status_code == 200 and "Pick one of this class's photos." in [
            str(m) for m in get_messages(response.wsgi_request)
        ]
        response = client.post(url, {"photo": "banner", "x": "3", "y": "3", "size": "3"})
        assert response.status_code == 200
        assert any("inside the photo" in str(m) for m in get_messages(response.wsgi_request))

    def it_leaves_a_post_already_on_instagram_alone(client, post):
        Submission.objects.filter(pk=post.pk).update(status=Submission.Status.POSTED)
        client = signed_in(_manager())
        response = client.get(reverse("social:layout", kwargs={"pk": post.pk}))
        assert response.status_code == 302
        assert "already on Instagram" in str(list(get_messages(response.wsgi_request))[0])

    def it_says_so_when_the_class_has_no_photo_yet(client, post):
        ClassOffering.objects.filter(pk=post.class_offering_id).update(image="")
        ClassImage.objects.filter(class_offering_id=post.class_offering_id).delete()
        client = signed_in(_manager())
        response = client.get(reverse("social:layout", kwargs={"pk": post.pk}))
        assert response.context["photos"] == [] and b"has no photos yet" in response.content


def describe_edit_layout_in_the_calendar_popup():
    @pytest.fixture
    def post(bucket) -> Submission:
        offering = _published(_day())
        class_posts.file_class_post(offering.class_record_id, _day().year, _day().month)
        return Submission.objects.get(plan_kind=Submission.PlanKind.SINGLE)

    CALENDAR = "/social-media/calendar/?month=2030-01"

    def it_opens_the_editor_inside_the_popup_from_the_popups_button(post):
        client = signed_in(_manager())
        popup = client.get(reverse("social:post", kwargs={"pk": post.pk}), {"popup": "1", "return": CALENDAR})
        assert b"data-social-edit-layout data-social-cal-open" in popup.content
        response = client.get(reverse("social:layout", kwargs={"pk": post.pk}), {"popup": "1", "return": CALENDAR})
        assert [t.name for t in response.templates][0] == "social/post_layout_popup.html"
        assert b"data-social-popup-form" in response.content and b"data-square-cancel" in response.content
        assert b'name="return" value="/social-media/calendar/?month=2030-01"' in response.content

    def it_answers_a_save_with_the_posts_popup_and_no_toast(post):
        client = signed_in(_manager())
        response = client.post(
            reverse("social:layout", kwargs={"pk": post.pk}),
            {"popup": "1", "return": CALENDAR, "photo": "banner", "x": "0", "y": "0", "size": "4"},
        )
        assert response.status_code == 302
        assert response["Location"].startswith(reverse("social:post", kwargs={"pk": post.pk}) + "?popup=1&return=")
        assert list(get_messages(response.wsgi_request)) == []

    def it_shows_a_mistake_inside_the_popup(post):
        client = signed_in(_manager())
        response = client.post(
            reverse("social:layout", kwargs={"pk": post.pk}),
            {"popup": "1", "return": CALENDAR, "photo": "banner", "x": "3", "y": "3", "size": "3"},
        )
        assert response.status_code == 200 and b"data-square-error" in response.content
        assert b"inside the photo" in response.content and list(get_messages(response.wsgi_request)) == []

    def it_sends_a_posted_one_back_to_its_popup_quietly_and_drops_a_return_to_another_site(post):
        Submission.objects.filter(pk=post.pk).update(status=Submission.Status.POSTED)
        client = signed_in(_manager())
        response = client.get(
            reverse("social:layout", kwargs={"pk": post.pk}), {"popup": "1", "return": "https://evil.invalid/"}
        )
        assert response.status_code == 302 and "evil.invalid" not in response["Location"]
        assert list(get_messages(response.wsgi_request)) == []


def describe_edit_layout_from_the_inbox():
    """An Inbox card for a filed class post opens Edit Layout in the calendar's popup, and a save comes back
    to the Inbox (#1551, AC1)."""

    INBOX = "/social-media/inbox/"

    @pytest.fixture
    def post(bucket) -> Submission:
        offering = _published(_day())
        class_posts.file_class_post(offering.class_record_id, _day().year, _day().month)
        return Submission.objects.get(plan_kind=Submission.PlanKind.SINGLE)

    def it_puts_edit_layout_on_a_class_posts_card_and_the_popup_on_the_page(post):
        from tests.social.factories import make_post

        own = make_post(caption="Pebblecrest member post")
        content = signed_in(_manager()).get(reverse("social:inbox")).content.decode()
        card = content.split(f'data-social-item="{post.pk}"')[1].split("</article>")[0]
        layout = reverse("social:layout", kwargs={"pk": post.pk})
        assert (
            f'href="{layout}?done=return"' in card
            and 'hx-boost="false" data-social-cal-open data-social-edit-layout' in card
        )
        other = content.split(f'data-social-item="{own.pk}"')[1].split("</article>")[0]
        assert "data-social-edit-layout" not in other
        assert "data-social-dialog" in content and "js/square_cropper.js" in content

    def it_carries_done_return_on_the_popups_form(post):
        response = signed_in(_manager()).get(
            reverse("social:layout", kwargs={"pk": post.pk}), {"popup": "1", "return": INBOX, "done": "return"}
        )
        assert b'name="done" value="return"' in response.content
        assert b'name="return" value="/social-media/inbox/"' in response.content

    def it_saves_and_goes_back_to_the_inbox_with_a_toast(post):
        response = signed_in(_manager()).post(
            reverse("social:layout", kwargs={"pk": post.pk}),
            {"popup": "1", "return": INBOX, "done": "return", "photo": "banner", "x": "0", "y": "0", "size": "4"},
        )
        assert response.status_code == 204 and response["X-Social-Go"] == INBOX
        assert "Layout saved." in str(list(get_messages(response.wsgi_request))[0])
        record = post.class_offering.class_record
        record.refresh_from_db()
        assert record.square_box == (0, 0, 4)

    def it_goes_back_to_the_post_popup_without_a_return(post):
        response = signed_in(_manager()).post(
            reverse("social:layout", kwargs={"pk": post.pk}),
            {"popup": "1", "done": "return", "photo": "banner", "x": "0", "y": "0", "size": "4"},
        )
        assert response["Location"].startswith(reverse("social:post", kwargs={"pk": post.pk}) + "?popup=1")

    def it_shows_the_clean_title_above_the_framed_slide(post):
        day = _day()
        ClassOffering.objects.filter(pk=post.class_offering_id).update(
            title=f"Glimmerwick Torchcraft {day.month}-{day.day}"
        )
        response = signed_in(_manager()).get(reverse("social:layout", kwargs={"pk": post.pk}))
        assert response.context["slide_title"] == "Glimmerwick Torchcraft"


def describe_duplicate():
    """A duplicated class starts with the square photo the team chose for the one it came from (#1551, AC8)."""

    def it_points_the_copys_square_at_the_copys_own_gallery_photo():
        offering = ClassOfferingFactory()
        ClassImageFactory(class_offering=offering, image=_photo(10, 6, "red"), sort_order=0)
        chosen = ClassImageFactory(class_offering=offering, image=_photo(10, 6), sort_order=1)
        offering.class_record.set_square_photo(chosen, 2, 0, 6)
        copy = ClassOffering.objects.get(pk=offering.pk).duplicate()
        record = copy.class_record
        record.refresh_from_db()
        assert record.pk != offering.class_record_id
        assert record.square_box == (2, 0, 6)
        assert record.square_photo is not None and record.square_photo.class_offering_id == copy.pk
        assert record.square_photo.image.name == chosen.image.name
        assert ClassImage.objects.get(pk=chosen.pk).class_offering_id == offering.pk

    def it_keeps_a_square_cut_from_the_banner_on_the_copys_banner():
        offering = ClassOfferingFactory()
        offering.class_record.set_square_photo(None, 1, 0, 3)
        record = ClassOffering.objects.get(pk=offering.pk).duplicate().class_record
        record.refresh_from_db()
        assert (record.square_photo, record.square_box) == (None, (1, 0, 3))

    def it_leaves_a_banner_square_behind_when_it_was_drawn_on_another_runs_banner():
        first = ClassOfferingFactory()
        rerun = ClassOffering.objects.get(pk=first.pk).duplicate_as_new_run()
        rerun.image.save("pebblecrest-wide.png", _photo(10, 6), save=True)
        record = first.class_record
        assert record.square_banner_run() == rerun
        record.set_square_photo(None, 2, 0, 6)
        copy_record = ClassOffering.objects.get(pk=first.pk).duplicate().class_record
        copy_record.refresh_from_db()
        assert (copy_record.square_photo, copy_record.square_box) == (None, None)
        from_banner_run = ClassOffering.objects.get(pk=rerun.pk).duplicate().class_record
        from_banner_run.refresh_from_db()
        assert (from_banner_run.square_photo, from_banner_run.square_box) == (None, (2, 0, 6))

    def it_leaves_the_square_unchosen_when_the_photo_belongs_to_another_run():
        first = ClassOfferingFactory()
        rerun = ClassOffering.objects.get(pk=first.pk).duplicate_as_new_run()
        photo = ClassImageFactory(class_offering=rerun, image=_photo(10, 6))
        first.class_record.set_square_photo(photo, 0, 0, 6)
        record = ClassOffering.objects.get(pk=first.pk).duplicate().class_record
        record.refresh_from_db()
        assert (record.square_photo, record.square_box) == (None, None)

    def it_leaves_a_class_with_no_square_chosen_without_one():
        record = ClassOffering.objects.get(pk=ClassOfferingFactory().pk).duplicate().class_record
        record.refresh_from_db()
        assert record.square_box is None

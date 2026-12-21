"""BDD specs for cropping the member photo on its two editors, and the avatars that show it (#1814).

Settings > Profile photo and Teach > Instructor Profile both carry the square crop frame: a
picked photo opens it, and Adjust photo reopens it on the original with the saved box. The box
posts in the hidden ``hero_crop`` field beside the photo; these specs drive both pages through
real posts, then check that the surfaces showing a member photo read the cut copy, and that an
unframed photo still shows the original. The model's own behaviour is in
``tests/membership/member_photo_crop_spec.py``.
"""

from __future__ import annotations

import html
import re
from io import BytesIO
from pathlib import Path

import pytest
from django.conf import settings
from django.contrib.auth.models import User
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from PIL import Image

from classes.factories import InstructorFactory, UserFactory
from membership.models import Member
from tests.membership.factories import MemberFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db

_CONTACTS = {
    "contacts-TOTAL_FORMS": "0",
    "contacts-INITIAL_FORMS": "0",
    "contacts-MIN_NUM_FORMS": "0",
    "contacts-MAX_NUM_FORMS": "1000",
}
ORIGINAL = "members/profile/sample.png"
CUT = "members/profile-crops/sample-crop.jpg"


def _upload(name: str = "me.png", *, width: int = 400, height: int = 300) -> SimpleUploadedFile:
    buf = BytesIO()
    Image.new("RGB", (width, height), "teal").save(buf, format="PNG")
    return SimpleUploadedFile(name, buf.getvalue(), content_type="image/png")


def _signed_in(client: Client, username: str = "framer") -> Member:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="pass")
    client.force_login(user)
    return user.member


def _post_settings(client: Client, **data: object):
    return client.post(reverse("hub_user_settings"), {**_CONTACTS, "form_id": "profile", **data}, follow=True)


def _size(name: str) -> tuple[int, int]:
    with default_storage.open(name, "rb") as handle:
        return Image.open(handle).size


def _framed(member: Member) -> Member:
    member.profile_photo = _upload()
    member.set_photo_crop({"x": 50, "y": 40, "w": 200, "h": 200})
    member.save()
    return member


def describe_settings():
    def it_opens_a_square_frame_with_a_round_preview_for_a_picked_photo(client: Client):
        _signed_in(client)

        page = client.get(f"{reverse('hub_user_settings')}?tab=profile").content.decode()

        assert 'data-hero-crop-lock="square"' in page
        assert "data-hero-crop-mount" in page
        assert "data-hero-crop-avatar" in page
        assert "data-hero-crop-input" in page
        assert "js/hero_cropper" in page
        assert "Adjust photo" not in page

    def it_saves_the_original_the_box_and_a_square_cut(client: Client):
        member = _signed_in(client)

        response = _post_settings(client, profile_photo=_upload(), hero_crop='{"x": 100, "y": 50, "w": 180, "h": 180}')

        assert "Profile updated." in [str(m) for m in response.context["messages"]]
        member.refresh_from_db()
        assert _size(member.profile_photo.name) == (400, 300)
        assert member.hero_crop_box == (100, 50, 180, 180)
        assert _size(member.profile_photo_cropped.name) == (180, 180)

    def it_offers_adjust_photo_on_the_original_with_the_saved_box(client: Client):
        member = _framed(_signed_in(client))

        page = client.get(f"{reverse('hub_user_settings')}?tab=profile").content.decode()

        assert "Adjust photo" in page
        assert f'data-crop-source="{member.profile_photo.url}"' in page
        assert html.escape(member.photo_crop_json) in page

    def it_reframes_without_a_new_upload_and_removes_the_old_cut(client: Client, django_capture_on_commit_callbacks):
        member = _framed(_signed_in(client))
        original, old_cut = member.profile_photo.name, member.profile_photo_cropped.name

        with django_capture_on_commit_callbacks(execute=True):
            _post_settings(client, hero_crop='{"x": 0, "y": 0, "w": 300, "h": 300}')

        member.refresh_from_db()
        assert member.profile_photo.name == original
        assert _size(member.profile_photo_cropped.name) == (300, 300)
        assert not default_storage.exists(old_cut)

    def it_leaves_the_frame_alone_when_the_page_saves_without_touching_the_photo(client: Client):
        member = _framed(_signed_in(client))
        cut = member.profile_photo_cropped.name

        _post_settings(client, preferred_name="Renamed", hero_crop="")

        member.refresh_from_db()
        assert member.preferred_name == "Renamed"
        assert member.profile_photo_cropped.name == cut

    def it_clears_the_old_frame_and_both_old_files_for_a_new_photo(client: Client, django_capture_on_commit_callbacks):
        member = _framed(_signed_in(client))
        old_original, old_cut = member.profile_photo.name, member.profile_photo_cropped.name

        with django_capture_on_commit_callbacks(execute=True):
            _post_settings(client, profile_photo=_upload("new.png"))

        member.refresh_from_db()
        assert member.hero_crop_box == (None, None, None, None)
        assert member.profile_photo_cropped.name == ""
        assert not default_storage.exists(old_original)
        assert not default_storage.exists(old_cut)

    def describe_when_the_photo_is_rejected():
        def it_keeps_the_other_edits_and_the_saved_frame(client: Client):
            member = _framed(_signed_in(client))
            cut, box = member.profile_photo_cropped.name, member.hero_crop_box
            bad = SimpleUploadedFile("me.png", b"not an image", content_type="image/png")

            response = _post_settings(
                client, preferred_name="Kept", profile_photo=bad, hero_crop='{"x": 1, "y": 1, "w": 9, "h": 9}'
            )

            member.refresh_from_db()
            assert member.preferred_name == "Kept"
            assert member.hero_crop_box == box
            assert member.profile_photo_cropped.name == cut
            assert any("new photo wasn't" in str(m) for m in response.context["messages"])

        def it_names_a_malformed_box_as_the_reason(client: Client):
            member = _signed_in(client)

            response = _post_settings(client, preferred_name="Kept", hero_crop="not json")

            member.refresh_from_db()
            assert member.preferred_name == "Kept"
            assert any("Crop box is malformed" in str(m) for m in response.context["messages"])

        def it_refuses_a_box_larger_than_any_photo_and_keeps_the_saved_frame(client: Client):
            member = _framed(_signed_in(client))
            cut, box = member.profile_photo_cropped.name, member.hero_crop_box

            response = _post_settings(
                client, preferred_name="Kept", hero_crop='{"x": 0, "y": 0, "w": 3000000000, "h": 3000000000}'
            )

            member.refresh_from_db()
            assert member.preferred_name == "Kept"
            assert member.hero_crop_box == box
            assert default_storage.exists(cut)
            assert any("larger than any photo" in str(m) for m in response.context["messages"])

        def it_refuses_a_box_that_is_not_square(client: Client):
            member = _framed(_signed_in(client))
            box = member.hero_crop_box

            response = _post_settings(client, preferred_name="Kept", hero_crop='{"x": 0, "y": 0, "w": 200, "h": 120}')

            member.refresh_from_db()
            assert member.preferred_name == "Kept"
            assert member.hero_crop_box == box
            assert any("must be square" in str(m) for m in response.context["messages"])


def describe_instructor_profile():
    def it_offers_the_same_frame_and_saves_the_same_way(client: Client):
        instructor = InstructorFactory(user=UserFactory(username="teacher@example.com"))
        client.force_login(instructor.user)

        assert 'data-hero-crop-lock="square"' in client.get(reverse("classes:teach_profile")).content.decode()
        client.post(
            reverse("classes:teach_profile"),
            {
                **_CONTACTS,
                "instructor_bio": "Bio.",
                "profile_photo": _upload(),
                "hero_crop": '{"x": 0, "y": 0, "w": 250, "h": 250}',
            },
        )

        instructor.refresh_from_db()
        assert instructor.hero_crop_box == (0, 0, 250, 250)
        assert _size(instructor.profile_photo_cropped.name) == (250, 250)
        assert "Adjust photo" in client.get(reverse("classes:teach_profile")).content.decode()


def describe_delete_photo():
    def it_removes_the_original_and_the_cut_copy(client: Client, django_capture_on_commit_callbacks):
        member = _framed(_signed_in(client))
        original, cut = member.profile_photo.name, member.profile_photo_cropped.name

        with django_capture_on_commit_callbacks(execute=True):
            client.post(reverse("hub_profile_photo_delete"))

        member.refresh_from_db()
        assert not member.display_photo
        assert not default_storage.exists(original)
        assert not default_storage.exists(cut)


def describe_the_surfaces():
    def it_shows_the_cut_copy_in_the_navbar(client: Client):
        member = _signed_in(client)
        Member.objects.filter(pk=member.pk).update(profile_photo=ORIGINAL, profile_photo_cropped=CUT)

        page = client.get(reverse("hub_user_settings")).content.decode()

        assert page.count(default_storage.url(CUT)) >= 2  # the navbar and the settings thumbnail
        assert f'<img src="{default_storage.url(ORIGINAL)}"' not in page

    def it_shows_the_cut_copy_in_the_member_directory(client: Client):
        _signed_in(client)
        MemberFactory(profile_photo=ORIGINAL, profile_photo_cropped=CUT, preferred_name="Framed Example")

        page = client.get(reverse("hub_member_directory")).content.decode()

        assert default_storage.url(CUT) in page
        assert default_storage.url(ORIGINAL) not in page

    def it_shows_the_original_for_a_photo_never_framed(client: Client):
        _signed_in(client)
        MemberFactory(profile_photo=ORIGINAL, preferred_name="Unframed Example")

        assert default_storage.url(ORIGINAL) in client.get(reverse("hub_member_directory")).content.decode()

    def it_shows_the_cut_copy_on_the_public_instructor_page(client: Client, settings):
        settings.ALLOWED_HOSTS = ["classes.pastlives.space", "testserver"]
        settings.PUBLIC_HOSTS = ["classes.pastlives.space"]
        InstructorFactory(instructor_slug="framed", profile_photo=ORIGINAL, profile_photo_cropped=CUT)

        page = client.get("/classes/instructors/framed/", HTTP_HOST="classes.pastlives.space", secure=True)

        assert default_storage.url(CUT) in page.content.decode()
        assert default_storage.url(ORIGINAL) not in page.content.decode()


# Every place that shows a member photo reads Member.display_photo; only the two editors name the
# original, as the file to upload and the one Adjust photo reopens.
_READS_THE_ORIGINAL = re.compile(r"\.profile_photo(?:\.url\b|\s*%\}|\s+and\b|\s+or\b)")
_EDITORS = {"templates/hub/user_settings.html", "templates/classes/teach/profile.html"}


def describe_no_surface_reads_the_original():
    def it_holds_for_every_template():
        root = Path(settings.BASE_DIR)
        offenders = [
            str(path.relative_to(root))
            for path in (root / "templates").rglob("*.html")
            if str(path.relative_to(root)) not in _EDITORS and _READS_THE_ORIGINAL.search(path.read_text())
        ]

        assert offenders == []

    def it_holds_for_the_python_that_builds_photo_urls():
        root = Path(settings.BASE_DIR)
        sources = [
            path
            for app in ("classes", "core", "hub", "membership", "sell", "tours", "api")
            for path in (root / app).rglob("*.py")
            if "spec" not in path.parts and "migrations" not in path.parts
        ]

        assert [str(p.relative_to(root)) for p in sources if "profile_photo.url" in p.read_text()] == []

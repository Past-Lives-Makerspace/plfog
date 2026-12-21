"""BDD specs for the member photo's square crop (#1814): the box, the cut copy and their files.

The crop frame on Settings and the Instructor Profile tab posts a box in pixels on the photo;
``Member.save`` keeps a square copy cut to it (``profile_photo_cropped``), and
``Member.display_photo`` is the one accessor every avatar reads. These specs hold the model to
that: the cut, an adjust with no upload, a replace and a delete cleaning up both files, and the
fallback to the original for every photo that was never framed.
"""

from __future__ import annotations

from io import BytesIO

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from PIL import Image

from membership.models import Member
from tests.membership.factories import MemberFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db


def _png(width: int = 400, height: int = 300, color: str = "teal") -> bytes:
    buf = BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def _upload(name: str = "me.png", *, width: int = 400, height: int = 300) -> SimpleUploadedFile:
    return SimpleUploadedFile(name, _png(width, height), content_type="image/png")


def _framed(box: dict[str, int] | None = None, *, member: Member | None = None) -> Member:
    """A member whose photo is stored and framed with ``box`` (a 200px square by default)."""
    member = member or MemberFactory()
    member.profile_photo = _upload()
    member.set_photo_crop(box or {"x": 50, "y": 40, "w": 200, "h": 200})
    member.save()
    member.refresh_from_db()
    return member


def _size(file) -> tuple[int, int]:
    with default_storage.open(file.name, "rb") as handle:
        return Image.open(handle).size


def describe_display_photo():
    def it_is_empty_without_a_photo():
        assert not MemberFactory().display_photo

    def it_is_the_original_when_the_photo_was_never_framed():
        member = MemberFactory()
        member.profile_photo.save("old.png", ContentFile(_png()), save=True)
        member.refresh_from_db()

        assert member.profile_photo_cropped.name == ""
        assert member.display_photo.name == member.profile_photo.name

    def it_is_the_cut_copy_once_the_member_framed_the_photo():
        member = _framed()

        assert member.display_photo.name == member.profile_photo_cropped.name
        assert member.display_photo.name.startswith("members/profile-crops/")


def describe_the_crop_box_mixin():
    def it_names_the_member_photo_as_the_image_the_box_is_drawn_on():
        assert MemberFactory.build().get_hero_image_field_name() == "profile_photo"


def describe_photo_crop_json():
    def it_is_empty_with_no_cut_copy():
        assert MemberFactory().photo_crop_json == ""

    def it_is_the_saved_box_for_the_adjust_frame():
        assert _framed().photo_crop_json == '{"x": 50, "y": 40, "w": 200, "h": 200}'


def describe_saving_a_framed_photo():
    def it_keeps_the_original_and_the_box_and_cuts_a_square_copy():
        member = _framed()

        assert _size(member.profile_photo) == (400, 300)
        assert member.hero_crop_box == (50, 40, 200, 200)
        assert _size(member.profile_photo_cropped) == (200, 200)

    def it_cuts_on_the_first_save_of_a_new_member():
        member = Member(membership_plan=MembershipPlanFactory(), full_legal_name="New Example")
        member.profile_photo = _upload()
        member.set_photo_crop({"x": 0, "y": 0, "w": 300, "h": 300})
        member.save()

        assert _size(member.profile_photo_cropped) == (300, 300)

    def it_scales_the_box_with_an_upload_downsized_to_the_profile_cap():
        member = MemberFactory()
        member.profile_photo = _upload(width=800, height=600)
        member.set_photo_crop({"x": 200, "y": 100, "w": 400, "h": 400})
        with override_settings(IMAGE_MAX_LONG_EDGE_PROFILE=400):
            member.save()

        assert member.hero_crop_box == (100, 50, 200, 200)
        assert _size(member.profile_photo) == (400, 300)
        assert _size(member.profile_photo_cropped) == (200, 200)

    def it_leaves_no_copy_for_a_box_off_the_photo():
        member = _framed({"x": 900, "y": 900, "w": 100, "h": 100})

        assert member.profile_photo_cropped.name == ""
        assert member.display_photo.name == member.profile_photo.name

    def it_leaves_no_copy_when_the_photo_cannot_be_read():
        member = MemberFactory()
        member.profile_photo.save("broken.png", ContentFile(b"not an image"), save=True)
        member.set_photo_crop({"x": 0, "y": 0, "w": 10, "h": 10})
        member.save()

        assert member.profile_photo_cropped.name == ""


def describe_adjusting_without_a_new_upload():
    def it_cuts_a_new_copy_and_removes_the_old_one_from_storage(django_capture_on_commit_callbacks):
        member = _framed()
        old_copy = member.profile_photo_cropped.name
        original = member.profile_photo.name

        member.set_photo_crop({"x": 100, "y": 50, "w": 150, "h": 150})
        with django_capture_on_commit_callbacks(execute=True):
            member.save()

        assert member.profile_photo.name == original
        assert member.hero_crop_box == (100, 50, 150, 150)
        assert member.profile_photo_cropped.name != old_copy
        assert _size(member.profile_photo_cropped) == (150, 150)
        assert not default_storage.exists(old_copy)
        assert default_storage.exists(original)

    def it_leaves_the_copy_alone_when_the_box_did_not_move():
        member = _framed()
        copy = member.profile_photo_cropped.name

        member.set_photo_crop({"x": 50, "y": 40, "w": 200, "h": 200})
        member.about_me = "Edited."
        member.save()

        assert member.profile_photo_cropped.name == copy
        assert default_storage.exists(copy)


def describe_replacing_the_photo():
    def it_clears_the_old_box_and_removes_both_old_files(django_capture_on_commit_callbacks):
        member = _framed()
        old_original, old_copy = member.profile_photo.name, member.profile_photo_cropped.name

        member.profile_photo = _upload("new.png")
        with django_capture_on_commit_callbacks(execute=True):
            member.save()

        assert member.hero_crop_box == (None, None, None, None)
        assert member.profile_photo_cropped.name == ""
        assert member.display_photo.name == member.profile_photo.name
        assert not default_storage.exists(old_original)
        assert not default_storage.exists(old_copy)

    def it_keeps_the_box_framed_on_the_new_photo_in_the_same_save(django_capture_on_commit_callbacks):
        member = _framed()
        old_copy = member.profile_photo_cropped.name

        member.profile_photo = _upload("new.png")
        member.set_photo_crop({"x": 10, "y": 10, "w": 120, "h": 120})
        with django_capture_on_commit_callbacks(execute=True):
            member.save()

        assert member.hero_crop_box == (10, 10, 120, 120)
        assert _size(member.profile_photo_cropped) == (120, 120)
        assert not default_storage.exists(old_copy)


def describe_deleting_the_photo():
    def it_removes_the_original_and_the_cut_copy(django_capture_on_commit_callbacks):
        member = _framed()
        original, copy = member.profile_photo.name, member.profile_photo_cropped.name

        with django_capture_on_commit_callbacks(execute=True):
            member.profile_photo.delete(save=True)
        member.refresh_from_db()

        assert not member.display_photo
        assert member.hero_crop_box == (None, None, None, None)
        assert not default_storage.exists(original)
        assert not default_storage.exists(copy)

    def it_removes_both_when_the_account_is_deleted(django_capture_on_commit_callbacks):
        from django.contrib.auth.models import User

        from membership.services.account_deletion import delete_own_account

        MembershipPlanFactory()
        member = _framed(member=User.objects.create_user(username="leaving", password="pass").member)
        original, copy = member.profile_photo.name, member.profile_photo_cropped.name

        with django_capture_on_commit_callbacks(execute=True):
            delete_own_account(member)
        member.refresh_from_db()

        assert member.profile_photo_cropped.name == ""
        assert member.hero_crop_w is None
        assert not default_storage.exists(original)
        assert not default_storage.exists(copy)


def describe_a_targeted_save():
    def it_skips_the_photo_when_it_names_neither_the_photo_nor_the_box():
        member = _framed()
        copy = member.profile_photo_cropped.name

        member.about_me = "Only this."
        member.save(update_fields=["about_me"])

        assert member.profile_photo_cropped.name == copy

    def it_writes_the_box_and_copy_with_a_save_naming_the_photo():
        member = _framed()

        member.profile_photo = ""
        member.save(update_fields=["profile_photo"])
        member.refresh_from_db()

        assert member.hero_crop_box == (None, None, None, None)
        assert member.profile_photo_cropped.name == ""

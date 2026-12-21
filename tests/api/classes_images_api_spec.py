"""BDD specs for a class's photos through the API: ``/api/v1/classes/manage/<id>/hero/`` and ``.../images/`` (#1795).

An admin token uploads, frames and removes the hero, and adds, describes, focuses, orders and removes
gallery photos. Each runs the composer's own photo code (``classes.class_images``), so the same file is
refused with the same words, stored the same way and cleaned up the same way. Files land in the test
run's local media folder (the root conftest's ``FileSystemStorage`` and ``MEDIA_ROOT``), never R2.
"""

from __future__ import annotations

import json
from datetime import timedelta
from io import BytesIO
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.models.signals import post_save
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from factory.django import mute_signals
from PIL import Image
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from api.permissions import LOCKED_OUT
from classes import class_images
from classes.authoring_api import NOT_WRITABLE, REORDER_MISMATCH
from classes.factories import ClassImageFactory, ClassOfferingFactory, ClassSessionFactory, daytime
from classes.models import MAX_GALLERY_IMAGES, ClassImage, ClassOffering
from core.images import GALLERY_FOCUS_INVALID, cut_hero_crop, image_upload_refusal
from membership.models import Member
from tests.membership.factories import GuildFactory, MemberFactory

pytestmark = pytest.mark.django_db

User = get_user_model()
LIST = "/api/v1/classes/manage/"


def _hero_url(offering: ClassOffering) -> str:
    return f"{LIST}{offering.pk}/hero/"


def _images_url(offering: ClassOffering) -> str:
    return f"{LIST}{offering.pk}/images/"


def _image_url(img: ClassImage) -> str:
    return f"{LIST}{img.class_offering_id}/images/{img.pk}/"


def _with_user(member: Member, prefix: str) -> Member:
    with mute_signals(post_save):
        user = User.objects.create(username=f"{prefix}_{member.pk}", email=f"{prefix}_{member.pk}@test.invalid")
    Member.objects.filter(pk=member.pk).update(user=user)
    member.user = user
    return member


def _client(member: Member) -> APIClient:
    token, _ = Token.objects.get_or_create(user=member.user)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
    return client


def _picture(name: str = "bowl.png", size: tuple[int, int] = (40, 30), fmt: str = "PNG", **save: Any) -> bytes:
    buf = BytesIO()
    image = Image.new("RGB", size, (200, 120, 40))
    # A stripe, so a crop of one part differs from a crop of another.
    for x in range(size[0] // 2):
        for y in range(size[1]):
            image.putpixel((x, y), (10, 90, 160))
    image.save(buf, fmt, **save)
    return buf.getvalue()


def _upload(
    content: bytes | None = None, name: str = "bowl.png", content_type: str = "image/png"
) -> SimpleUploadedFile:
    return SimpleUploadedFile(name, _picture() if content is None else content, content_type=content_type)


def _rotated_jpeg() -> bytes:
    """A 300 by 200 JPEG whose EXIF says to turn it a quarter, as a phone saves a portrait shot."""
    exif = Image.Exif()
    exif[0x0112] = 6
    return _picture(size=(300, 200), fmt="JPEG", exif=exif.tobytes())


#: ``core.validators.validate_image_pixels``'s refusal of an 8000 by 8000 photo.
TOO_MANY_PIXELS = "That image is 8,000 by 8,000 pixels, too large to open. Choose one under 50 million pixels."


def _huge() -> SimpleUploadedFile:
    """An 8000 by 8000 PNG: 64 million pixels in a few hundred kilobytes, one flat colour."""
    return _upload(_flat_png(8000), "huge.png")


def _flat_png(side: int) -> bytes:
    buf = BytesIO()
    Image.new("1", (side, side)).save(buf, "PNG")
    return buf.getvalue()


def _stored(name: str) -> bool:
    return bool(name) and default_storage.exists(name)


@pytest.fixture
def admin() -> Member:
    return _with_user(MemberFactory(fog_role=Member.FogRole.ADMIN), "admin")


@pytest.fixture
def api(admin: Member) -> APIClient:
    return _client(admin)


@pytest.fixture
def draft() -> ClassOffering:
    """A draft class with the factory's hero and one gallery photo."""
    return ClassOfferingFactory(title="Bowl Turning")


@pytest.fixture
def live() -> ClassOffering:
    """A published public class with one date five days out."""
    offering = ClassOfferingFactory(title="Spoon Carving", status=ClassOffering.Status.PUBLISHED)
    start = daytime(timezone.now() + timedelta(days=5))
    ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + timedelta(hours=2))
    return offering


def describe_who_may_use_it():
    @pytest.fixture
    def routes(draft: ClassOffering) -> list[tuple[str, str]]:
        img = draft.gallery_images.get()
        return [
            ("put", _hero_url(draft)),
            ("patch", _hero_url(draft)),
            ("delete", _hero_url(draft)),
            ("post", _images_url(draft)),
            ("patch", _image_url(img)),
            ("delete", _image_url(img)),
            ("post", f"{_images_url(draft)}reorder/"),
        ]

    def _unchanged(draft: ClassOffering) -> None:
        before = (draft.image.name, draft.gallery_images.count())
        draft.refresh_from_db()
        assert (draft.image.name, draft.gallery_images.count()) == before
        assert _stored(draft.image.name)

    def it_asks_a_visitor_with_no_token_to_sign_in(routes: list[tuple[str, str]], draft: ClassOffering):
        for method, url in routes:
            assert getattr(APIClient(), method)(url, {}, format="json").status_code == 401, (method, url)
        _unchanged(draft)

    @pytest.mark.parametrize("role", ["member", "instructor", "guild_lead"])
    def it_refuses_every_token_but_an_admins(role: str, routes: list[tuple[str, str]], draft: ClassOffering):
        member = _with_user(MemberFactory(), role)
        if role == "instructor":
            Member.objects.filter(pk=member.pk).update(instructor_oriented_at=timezone.now())
            ClassOffering.objects.filter(pk=draft.pk).update(instructor=member)
        if role == "guild_lead":
            GuildFactory(name="Wood Guild", guild_lead=member)
        client = _client(member)

        for method, url in routes:
            assert getattr(client, method)(url, {"image": _upload()}, format="multipart").status_code == 403, (
                method,
                url,
            )
        _unchanged(draft)

    @pytest.mark.parametrize("status", [Member.Status.FORMER, Member.Status.SUSPENDED, Member.Status.GUEST])
    def it_refuses_a_locked_out_admin(admin: Member, routes: list[tuple[str, str]], draft: ClassOffering, status: str):
        Member.objects.filter(pk=admin.pk).update(status=status)
        client = _client(admin)

        for method, url in routes:
            response = getattr(client, method)(url, {}, format="json")
            assert response.status_code == 403, (method, url)
            assert response.json() == {"detail": LOCKED_OUT.format(status=status)}, (method, url)
        _unchanged(draft)

    def it_answers_404_for_another_classs_photo(api: APIClient, draft: ClassOffering):
        other = ClassOfferingFactory(title="Other Class").gallery_images.get()

        url = f"{_images_url(draft)}{other.pk}/"
        assert api.patch(url, {"alt_text": "Not mine"}, format="json").status_code == 404
        assert api.delete(url).status_code == 404
        assert ClassImage.objects.filter(pk=other.pk).exists()

    def it_answers_404_for_no_such_class(api: APIClient):
        assert api.put(f"{LIST}999999/hero/", {"image": _upload()}, format="multipart").status_code == 404


def describe_uploading_the_hero():
    def it_stores_the_photo_with_no_crop_and_answers_its_absolute_address(api: APIClient, draft: ClassOffering):
        old = draft.image.name
        ClassOffering.objects.filter(pk=draft.pk).update(hero_crop_x=0, hero_crop_y=0, hero_crop_w=2, hero_crop_h=2)

        response = api.put(_hero_url(draft), {"image": _upload()}, format="multipart")

        assert response.status_code == 200, response.json()
        draft.refresh_from_db()
        assert draft.image.name != old
        assert _stored(draft.image.name)
        assert draft.hero_crop_box == (None, None, None, None)
        assert response.json() == {
            "image": f"http://testserver{draft.image.url}",
            "cropped": None,
            "hero_crop": None,
            "card_focus": None,
        }

    def it_removes_the_photo_it_replaced_and_its_cropped_copy(
        api: APIClient, draft: ClassOffering, django_capture_on_commit_callbacks: Any
    ):
        api.patch(_hero_url(draft), {"hero_crop": {"x": 0, "y": 0, "w": 2, "h": 2}}, format="json")
        draft.refresh_from_db()
        old, copy = draft.image.name, draft.hero_cropped.name
        assert _stored(old) and _stored(copy)

        with django_capture_on_commit_callbacks(execute=True):
            api.put(_hero_url(draft), {"image": _upload()}, format="multipart")

        draft.refresh_from_db()
        assert not _stored(old)
        assert not _stored(copy)
        assert not draft.hero_cropped

    def it_keeps_a_replaced_photo_another_class_still_shows(api: APIClient, draft: ClassOffering):
        shared = draft.image.name
        sibling = ClassOfferingFactory(title="Bowl Turning (copy)")
        ClassOffering.objects.filter(pk=sibling.pk).update(image=shared)

        api.put(_hero_url(draft), {"image": _upload()}, format="multipart")

        assert _stored(shared)

    def it_stores_the_photo_exactly_as_the_composers_upload_does(
        api: APIClient, admin: Member, draft: ClassOffering, settings: Any
    ):
        settings.IMAGE_MAX_LONG_EDGE_HERO = 120
        through_composer = ClassOfferingFactory(title="Composer Class")
        browser = Client()
        browser.force_login(admin.user)
        composer = browser.post(
            reverse("classes:teach_class_hero_upload", kwargs={"pk": through_composer.pk}),
            {"image": _upload(_rotated_jpeg(), "portrait.jpg", "image/jpeg")},
        )
        assert composer.status_code == 200, composer.content

        api.put(_hero_url(draft), {"image": _upload(_rotated_jpeg(), "portrait.jpg", "image/jpeg")}, format="multipart")

        draft.refresh_from_db()
        through_composer.refresh_from_db()
        with draft.image.open("rb") as mine, through_composer.image.open("rb") as theirs:
            stored, expected = Image.open(mine), Image.open(theirs)
            # Turned upright (taller than wide) and shrunk to the cap, as the composer stores it.
            assert stored.size == expected.size == (80, 120)
            assert stored.format == expected.format

    def it_shows_the_new_photo_on_the_public_class_page_and_the_public_read(api: APIClient, live: ClassOffering):
        api.put(_hero_url(live), {"image": _upload()}, format="multipart")
        live.refresh_from_db()

        page = Client().get(live.public_path)
        assert page.status_code == 200
        assert live.image.url.encode() in page.content
        detail = Client().get(f"/api/v1/classes/{live.class_record.slug}/").json()
        assert detail["image"]["url"] == f"http://testserver{live.image.url}"

    @pytest.mark.parametrize(
        ("upload", "why"),
        [
            pytest.param(
                lambda: SimpleUploadedFile("notes.png", b"not a picture at all", content_type="image/png"),
                "not an image",
                id="not-an-image",
            ),
            pytest.param(lambda: _upload(), "too big", id="too-big"),
        ],
    )
    def it_refuses_what_the_composer_refuses_with_its_message(
        api: APIClient, draft: ClassOffering, settings: Any, upload: Any, why: str
    ):
        if why == "too big":
            settings.MAX_UPLOAD_IMAGE_BYTES = 10
        old = draft.image.name
        expected = image_upload_refusal(upload())
        assert expected is not None

        response = api.put(_hero_url(draft), {"image": upload()}, format="multipart")

        assert response.status_code == 400
        assert response.json() == {"image": [expected]}
        draft.refresh_from_db()
        assert draft.image.name == old

    def it_refuses_a_photo_of_too_many_pixels(api: APIClient, draft: ClassOffering):
        old = draft.image.name

        response = api.put(_hero_url(draft), {"image": _huge()}, format="multipart")

        assert response.status_code == 400
        assert response.json() == {"image": [TOO_MANY_PIXELS]}
        draft.refresh_from_db()
        assert draft.image.name == old

    def it_refuses_a_request_with_no_file(api: APIClient, draft: ClassOffering):
        response = api.put(_hero_url(draft), {}, format="multipart")

        assert response.status_code == 400
        assert response.json() == {"image": [class_images.NO_FILE]}

    def it_takes_the_file_as_multipart_only(api: APIClient, draft: ClassOffering):
        assert api.put(_hero_url(draft), {"image": "bowl.png"}, format="json").status_code == 415


def describe_framing_the_hero():
    def it_cuts_the_same_copy_the_composer_cuts_for_the_same_box(api: APIClient, draft: ClassOffering):
        api.put(_hero_url(draft), {"image": _upload()}, format="multipart")
        draft.refresh_from_db()
        with draft.image.open("rb") as source:
            expected = cut_hero_crop(source.read(), (5, 4, 20, 10), stem="bowl")
        assert expected is not None

        response = api.patch(_hero_url(draft), {"hero_crop": {"x": 5, "y": 4, "w": 20, "h": 10}}, format="json")

        assert response.status_code == 200, response.json()
        draft.refresh_from_db()
        with draft.hero_cropped.open("rb") as copy:
            assert copy.read() == expected.read()
        assert response.json()["hero_crop"] == {"x": 5, "y": 4, "w": 20, "h": 10}
        assert response.json()["cropped"] == f"http://testserver{draft.hero_cropped.url}"

    def it_removes_the_copy_a_moved_box_replaces(
        api: APIClient, draft: ClassOffering, django_capture_on_commit_callbacks: Any
    ):
        api.put(_hero_url(draft), {"image": _upload()}, format="multipart")
        api.patch(_hero_url(draft), {"hero_crop": {"x": 0, "y": 0, "w": 20, "h": 10}}, format="json")
        draft.refresh_from_db()
        first = draft.hero_cropped.name

        with django_capture_on_commit_callbacks(execute=True):
            api.patch(_hero_url(draft), {"hero_crop": {"x": 20, "y": 0, "w": 20, "h": 10}}, format="json")

        draft.refresh_from_db()
        assert not _stored(first)
        assert _stored(draft.hero_cropped.name)

    def it_shows_the_cropped_copy_in_the_public_read(api: APIClient, live: ClassOffering):
        api.patch(_hero_url(live), {"hero_crop": {"x": 0, "y": 0, "w": 2, "h": 2}}, format="json")
        live.refresh_from_db()

        detail = Client().get(f"/api/v1/classes/{live.class_record.slug}/").json()
        assert detail["image"]["url"] == f"http://testserver{live.hero_cropped.url}"

    def it_sets_and_clears_the_card_focus(api: APIClient, draft: ClassOffering):
        response = api.patch(_hero_url(draft), {"card_focus": {"x": 30, "y": 70}}, format="json")

        assert response.json()["card_focus"] == {"x": 30, "y": 70}
        draft.refresh_from_db()
        assert draft.card_object_position == "30% 70%"

        assert api.patch(_hero_url(draft), {"card_focus": None}, format="json").json()["card_focus"] is None
        draft.refresh_from_db()
        assert (draft.card_focus_x, draft.card_focus_y) == (None, None)

    def it_keeps_what_was_left_out(api: APIClient, draft: ClassOffering):
        ClassOffering.objects.filter(pk=draft.pk).update(card_focus_x=10, card_focus_y=20)

        api.patch(_hero_url(draft), {"hero_crop": {"x": 0, "y": 0, "w": 2, "h": 2}}, format="json")
        draft.refresh_from_db()
        assert (draft.card_focus_x, draft.card_focus_y) == (10, 20)

        api.patch(_hero_url(draft), {"card_focus": {"x": 50, "y": 50}}, format="json")
        draft.refresh_from_db()
        assert draft.hero_crop_box == (0, 0, 2, 2)

        assert api.patch(_hero_url(draft), {}, format="json").status_code == 200

    @pytest.mark.parametrize(
        ("body", "errors"),
        [
            ({"hero_crop": {"x": 0, "y": 0, "w": 0, "h": 5}}, {"hero_crop": [class_images.CROP_NOT_POSITIVE]}),
            ({"hero_crop": {"x": -1, "y": 0, "w": 5, "h": 5}}, {"hero_crop": [class_images.CROP_NOT_POSITIVE]}),
            ({"card_focus": {"x": 101, "y": 0}}, {"card_focus": [class_images.FOCUS_OUT_OF_RANGE]}),
            (
                {"hero_crop": {"x": 0, "y": 0, "w": 0, "h": 5}, "card_focus": {"x": 0, "y": -1}},
                {"hero_crop": [class_images.CROP_NOT_POSITIVE], "card_focus": [class_images.FOCUS_OUT_OF_RANGE]},
            ),
            ({"focus": {"x": 1, "y": 1}}, {"focus": [NOT_WRITABLE]}),
        ],
    )
    def it_refuses_what_the_composer_refuses_and_saves_nothing(
        api: APIClient, draft: ClassOffering, body: dict[str, Any], errors: dict[str, list[str]]
    ):
        response = api.patch(_hero_url(draft), body, format="json")

        assert response.status_code == 400
        assert response.json() == errors
        draft.refresh_from_db()
        assert draft.hero_crop_box == (None, None, None, None)
        assert (draft.card_focus_x, draft.card_focus_y) == (None, None)

    @pytest.mark.parametrize("side", ["x", "y", "w", "h"])
    def it_refuses_a_box_past_what_the_row_holds_and_keeps_the_live_copy(
        api: APIClient, draft: ClassOffering, side: str, django_capture_on_commit_callbacks: Any
    ):
        api.patch(_hero_url(draft), {"hero_crop": {"x": 0, "y": 0, "w": 2, "h": 2}}, format="json")
        draft.refresh_from_db()
        copy = draft.hero_cropped.name
        box = {"x": 0, "y": 0, "w": 2, "h": 2, side: 3_000_000_000}

        with django_capture_on_commit_callbacks(execute=True):
            response = api.patch(_hero_url(draft), {"hero_crop": box}, format="json")

        assert response.status_code == 400
        assert response.json() == {"hero_crop": [class_images.CROP_MALFORMED]}
        draft.refresh_from_db()
        assert draft.hero_crop_box == (0, 0, 2, 2)
        assert draft.hero_cropped.name == copy
        assert _stored(copy)

    def it_takes_a_box_at_the_largest_value_the_row_holds(api: APIClient, draft: ClassOffering):
        big = class_images.CROP_MAX
        response = api.patch(_hero_url(draft), {"hero_crop": {"x": big, "y": 0, "w": big, "h": 1}}, format="json")

        assert response.status_code == 200, response.json()
        draft.refresh_from_db()
        assert draft.hero_crop_box == (big, 0, big, 1)

    def it_refuses_a_value_of_the_wrong_json_type(api: APIClient, draft: ClassOffering):
        response = api.patch(_hero_url(draft), {"hero_crop": {"x": "left", "y": 0, "w": 5, "h": 5}}, format="json")

        assert response.status_code == 400
        assert set(response.json()["hero_crop"]) == {"x"}

    def it_refuses_a_box_missing_a_side(api: APIClient, draft: ClassOffering):
        assert api.patch(_hero_url(draft), {"hero_crop": {"x": 0, "y": 0, "w": 5}}, format="json").status_code == 400


def describe_the_composers_crop_and_focus_fields():
    """The composer form reads its hidden fields' JSON through the same checks."""

    def it_still_refuses_a_box_that_is_not_json():
        from classes.forms import ClassOfferingForm

        form = ClassOfferingForm({"hero_crop": "{not json", "card_focus": "{not json"})
        form.is_valid()

        assert form.errors["hero_crop"] == [class_images.CROP_MALFORMED]
        assert form.errors["card_focus"] == [class_images.FOCUS_MALFORMED]

    @pytest.mark.parametrize("side", ["x", "y", "w", "h"])
    def it_refuses_a_box_past_what_the_row_holds(side: str):
        from classes.forms import ClassOfferingForm

        box = {"x": 0, "y": 0, "w": 2, "h": 2, side: 3_000_000_000}
        form = ClassOfferingForm({"hero_crop": json.dumps(box)})
        form.is_valid()

        assert form.errors["hero_crop"] == [class_images.CROP_MALFORMED]

    def it_refuses_an_infinite_value_rather_than_failing():
        from classes.forms import ClassOfferingForm

        form = ClassOfferingForm(
            {"hero_crop": '{"x": Infinity, "y": 0, "w": 2, "h": 2}', "card_focus": '{"x": Infinity, "y": 0}'}
        )
        form.is_valid()

        assert form.errors["hero_crop"] == [class_images.CROP_MALFORMED]
        assert form.errors["card_focus"] == [class_images.FOCUS_MALFORMED]


def describe_removing_the_hero():
    def it_removes_the_photo_its_box_and_its_copy(
        api: APIClient, draft: ClassOffering, django_capture_on_commit_callbacks: Any
    ):
        api.patch(_hero_url(draft), {"hero_crop": {"x": 0, "y": 0, "w": 2, "h": 2}}, format="json")
        draft.refresh_from_db()
        photo, copy = draft.image.name, draft.hero_cropped.name

        with django_capture_on_commit_callbacks(execute=True):
            response = api.delete(_hero_url(draft))

        assert response.status_code == 204
        draft.refresh_from_db()
        assert not draft.image
        assert not draft.hero_cropped
        assert draft.hero_crop_box == (None, None, None, None)
        assert not _stored(photo)
        assert not _stored(copy)
        assert api.get(f"{LIST}{draft.pk}/").json()["hero"]["image"] is None


def describe_adding_a_gallery_photo():
    def it_stores_it_at_the_end_and_answers_its_absolute_address(api: APIClient, draft: ClassOffering):
        last = draft.gallery_images.get().sort_order

        response = api.post(_images_url(draft), {"image": _upload()}, format="multipart")

        assert response.status_code == 201, response.json()
        img = ClassImage.objects.get(pk=response.json()["id"])
        assert _stored(img.image.name)
        assert response.json() == {
            "id": img.pk,
            "url": f"http://testserver{img.image.url}",
            "alt_text": "",
            "sort_order": last + 1,
            "focus": None,
        }

    def it_resyncs_a_listed_eventbrite_class(api: APIClient, draft: ClassOffering):
        ClassOffering.objects.filter(pk=draft.pk).update(eventbrite_sync_state=ClassOffering.EventbriteSyncState.LISTED)

        api.post(_images_url(draft), {"image": _upload()}, format="multipart")

        draft.refresh_from_db()
        assert draft.eventbrite_sync_state == ClassOffering.EventbriteSyncState.PENDING

    def it_stores_it_exactly_as_the_composers_upload_does(
        api: APIClient, admin: Member, draft: ClassOffering, settings: Any
    ):
        settings.IMAGE_MAX_LONG_EDGE_GALLERY = 90
        through_composer = ClassOfferingFactory(title="Composer Class")
        browser = Client()
        browser.force_login(admin.user)
        composer = browser.post(
            reverse("classes:teach_class_image_upload", kwargs={"pk": through_composer.pk}),
            {"image": _upload(_rotated_jpeg(), "portrait.jpg", "image/jpeg")},
        )
        assert composer.status_code == 200, composer.content

        response = api.post(
            _images_url(draft), {"image": _upload(_rotated_jpeg(), "portrait.jpg", "image/jpeg")}, format="multipart"
        )

        mine = ClassImage.objects.get(pk=response.json()["id"])
        theirs = ClassImage.objects.get(pk=composer.json()["id"])
        assert (mine.sort_order, mine.alt_text) == (theirs.sort_order, theirs.alt_text)
        with mine.image.open("rb") as stored, theirs.image.open("rb") as expected:
            assert Image.open(stored).size == Image.open(expected).size == (60, 90)

    def it_refuses_a_photo_past_the_limit(api: APIClient, draft: ClassOffering):
        ClassImageFactory.create_batch(MAX_GALLERY_IMAGES - 1, class_offering=draft)

        response = api.post(_images_url(draft), {"image": _upload()}, format="multipart")

        assert response.status_code == 400
        assert response.json() == {"non_field_errors": [class_images.GALLERY_FULL]}
        assert draft.gallery_images.count() == MAX_GALLERY_IMAGES

    def it_refuses_a_photo_of_too_many_pixels(api: APIClient, draft: ClassOffering):
        response = api.post(_images_url(draft), {"image": _huge()}, format="multipart")

        assert response.status_code == 400
        assert response.json() == {"image": [TOO_MANY_PIXELS]}
        assert draft.gallery_images.count() == 1

    def it_refuses_a_file_that_is_not_an_image(api: APIClient, draft: ClassOffering):
        text = SimpleUploadedFile("notes.png", b"not a picture", content_type="image/png")
        expected = image_upload_refusal(SimpleUploadedFile("notes.png", b"not a picture", content_type="image/png"))

        response = api.post(_images_url(draft), {"image": text}, format="multipart")

        assert response.status_code == 400
        assert response.json() == {"image": [expected]}
        assert draft.gallery_images.count() == 1

    def it_refuses_a_request_with_no_file(api: APIClient, draft: ClassOffering):
        response = api.post(_images_url(draft), {}, format="multipart")

        assert response.json() == {"image": [class_images.NO_FILE]}


def describe_describing_a_gallery_photo():
    def it_sets_the_alt_text_and_focus(api: APIClient, draft: ClassOffering):
        img = draft.gallery_images.get()

        response = api.patch(
            _image_url(img), {"alt_text": "  A bowl on the lathe", "focus": {"x": 30, "y": 60}}, format="json"
        )

        assert response.status_code == 200, response.json()
        img.refresh_from_db()
        assert img.alt_text == "  A bowl on the lathe"
        assert img.object_position == "30% 60%"
        assert response.json()["focus"] == {"x": 30, "y": 60}
        assert response.json()["alt_text"] == "  A bowl on the lathe"

    def it_cuts_long_alt_text_as_the_composer_does(api: APIClient, draft: ClassOffering):
        img = draft.gallery_images.get()

        api.patch(_image_url(img), {"alt_text": "a" * 300}, format="json")

        img.refresh_from_db()
        assert img.alt_text == "a" * class_images.ALT_TEXT_MAX

    def it_resets_the_focus_with_nulls(api: APIClient, draft: ClassOffering):
        img = draft.gallery_images.get()
        img.set_focus((10, 10))

        response = api.patch(_image_url(img), {"focus": {"x": None, "y": None}}, format="json")

        assert response.json()["focus"] is None
        img.refresh_from_db()
        assert img.object_position == "50% 50%"

    @pytest.mark.parametrize(
        "focus",
        [None, {"x": 1.5, "y": 2}, {"x": "10", "y": 2}, {"x": True, "y": 2}, {"x": 101, "y": 2}, {"x": 1}],
    )
    def it_refuses_a_focus_the_composer_refuses_and_saves_nothing(api: APIClient, draft: ClassOffering, focus: Any):
        img = draft.gallery_images.get()

        response = api.patch(_image_url(img), {"alt_text": "Changed", "focus": focus}, format="json")

        assert response.status_code == 400
        assert response.json() == {"focus": [GALLERY_FOCUS_INVALID]}
        img.refresh_from_db()
        assert img.alt_text != "Changed"
        assert img.focus_x is None


def describe_ordering_the_gallery():
    def it_numbers_the_photos_in_the_order_sent(api: APIClient, draft: ClassOffering):
        first = draft.gallery_images.get()
        second, third = ClassImageFactory.create_batch(2, class_offering=draft)
        ClassOffering.objects.filter(pk=draft.pk).update(eventbrite_sync_state=ClassOffering.EventbriteSyncState.LISTED)

        response = api.post(f"{_images_url(draft)}reorder/", {"ids": [third.pk, first.pk, second.pk]}, format="json")

        assert response.status_code == 200, response.json()
        assert [row["id"] for row in response.json()] == [third.pk, first.pk, second.pk]
        assert [row["sort_order"] for row in response.json()] == [0, 1, 2]
        draft.refresh_from_db()
        assert draft.eventbrite_sync_state == ClassOffering.EventbriteSyncState.PENDING

    def it_refuses_a_list_that_is_not_every_photo_once(api: APIClient, draft: ClassOffering):
        first = draft.gallery_images.get()
        second = ClassImageFactory(class_offering=draft)

        response = api.post(f"{_images_url(draft)}reorder/", {"ids": [second.pk]}, format="json")

        assert response.status_code == 400
        assert response.json() == {"ids": [REORDER_MISMATCH.format(ids=f"{first.pk}, {second.pk}")]}


def describe_removing_a_gallery_photo():
    def it_removes_the_row_and_its_file(api: APIClient, draft: ClassOffering):
        img = draft.gallery_images.get()
        name = img.image.name

        response = api.delete(_image_url(img))

        assert response.status_code == 204
        assert not ClassImage.objects.filter(pk=img.pk).exists()
        assert not _stored(name)

    def it_keeps_a_file_a_copied_class_still_shows(api: APIClient, draft: ClassOffering):
        img = draft.gallery_images.get()
        copy = draft.duplicate()
        assert copy.gallery_images.get().image.name == img.image.name

        api.delete(_image_url(img))

        assert _stored(img.image.name)


def describe_the_class_read():
    def it_carries_the_hero_and_the_gallery(api: APIClient, draft: ClassOffering):
        img = draft.gallery_images.get()

        body = api.get(f"{LIST}{draft.pk}/").json()

        assert body["hero"]["image"] == f"http://testserver{draft.image.url}"
        assert body["images"] == [
            {
                "id": img.pk,
                "url": f"http://testserver{img.image.url}",
                "alt_text": img.alt_text,
                "sort_order": img.sort_order,
                "focus": None,
            }
        ]

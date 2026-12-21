"""BDD specs for the Class Types through the API: ``/api/v1/classes/manage/categories/`` (#1796).

An admin token lists, makes, changes and deletes Class Types with the admin Class Types screen's own
form, and uploads, boxes and removes a Class Type's hero with the class composer's photo code. A Class
Type classes are filed under is refused with a 409 naming how many, and so is the admin screen's
delete, which used to fail on it. Who may call these is in ``classes_cms_api_gates_spec.py``.
"""

from __future__ import annotations

from io import BytesIO
from typing import Any

import pytest
from django.contrib.messages import get_messages
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from PIL import Image
from rest_framework.test import APIClient

from classes import class_images
from classes.authoring_api import NOT_AN_OBJECT, NOT_WRITABLE
from classes.factories import CategoryFactory, ClassOfferingFactory
from classes.forms import CategoryForm
from classes.models import Category, CategoryInUse, ClassOffering, ClassRecord
from core.images import image_upload_refusal
from membership.models import Member
from tests.membership.factories import GuildFactory

pytestmark = pytest.mark.django_db

LIST = "/api/v1/classes/manage/categories/"
REQUIRED = "This field is required."


def _one(category: Category) -> str:
    return f"{LIST}{category.pk}/"


def _hero(category: Category) -> str:
    return f"{LIST}{category.pk}/hero/"


def _picture(size: tuple[int, int] = (40, 30)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", size, (200, 120, 40)).save(buf, "PNG")
    return buf.getvalue()


def _upload(content: bytes | None = None) -> SimpleUploadedFile:
    return SimpleUploadedFile("shop.png", _picture() if content is None else content, content_type="image/png")


@pytest.fixture
def portal(admin_member: Member) -> Client:
    """The same admin, signed in to the portal."""
    client = Client()
    client.force_login(admin_member.user)
    return client


@pytest.fixture
def woodworking() -> Category:
    return CategoryFactory(name="Woodworking", slug="woodworking", sort_order=2)


def describe_listing():
    def it_lists_every_class_type_in_catalog_order_with_how_many_classes_each_holds(admin_client: APIClient):
        guild = GuildFactory(name="Wood Guild")
        later = CategoryFactory(name="Woodworking", slug="woodworking", sort_order=2, guild=guild)
        first = CategoryFactory(name="Ceramics", slug="ceramics", sort_order=1)
        ClassOfferingFactory(category=later)
        ClassOfferingFactory(category=later)

        response = admin_client.get(LIST)

        assert response.status_code == 200
        rows = {row["slug"]: row for row in response.json()["results"]}
        assert [row["slug"] for row in response.json()["results"]].index("ceramics") < [
            row["slug"] for row in response.json()["results"]
        ].index("woodworking")
        assert rows["woodworking"] == {
            "id": later.pk,
            "name": "Woodworking",
            "slug": "woodworking",
            "sort_order": 2,
            "guild": guild.slug,
            "classes": 2,
            "hero": {"image": None, "hero_crop": None},
            "created_at": rows["woodworking"]["created_at"],
        }
        assert rows["ceramics"]["classes"] == 0
        assert rows["ceramics"]["guild"] is None
        assert first.pk == rows["ceramics"]["id"]

    def it_reads_one(admin_client: APIClient, woodworking: Category):
        response = admin_client.get(_one(woodworking))

        assert response.status_code == 200
        assert response.json()["name"] == "Woodworking"

    def it_answers_404_for_no_such_class_type(admin_client: APIClient):
        assert admin_client.get(f"{LIST}987654/").status_code == 404
        assert admin_client.patch(f"{LIST}987654/", {"name": "x"}, format="json").status_code == 404
        assert admin_client.delete(f"{LIST}987654/").status_code == 404
        assert admin_client.delete(f"{LIST}987654/hero/").status_code == 404


def describe_the_class_count():
    """``classes`` is the count the delete refuses on, so 0 always means a delete will go through."""

    def it_counts_a_class_whose_record_alone_is_filed_under_it(admin_client: APIClient, woodworking: Category):
        ClassRecord.objects.create(slug="lone-record", title="Lone Record", category=woodworking)

        assert admin_client.get(_one(woodworking)).json()["classes"] == 1
        assert admin_client.delete(_one(woodworking)).status_code == 409

    def it_counts_runs_not_also_listed_classes(admin_client: APIClient, woodworking: Category):
        ClassOfferingFactory(category=woodworking)
        ClassOfferingFactory(category=woodworking)
        ClassOfferingFactory().also_listed_under.add(woodworking)

        assert admin_client.get(_one(woodworking)).json()["classes"] == 2

    def it_lists_in_the_same_number_of_queries_however_many_class_types(admin_client: APIClient):
        def add(count: int) -> None:
            for _ in range(count):
                ClassOfferingFactory(category=CategoryFactory(guild=GuildFactory()))

        add(2)
        with CaptureQueriesContext(connection) as few:
            admin_client.get(LIST)
        add(5)
        with CaptureQueriesContext(connection) as many:
            response = admin_client.get(LIST)

        assert response.status_code == 200
        assert len(many) == len(few)


def describe_creating():
    def it_makes_a_class_type_as_the_admin_screen_does(admin_client: APIClient, portal: Client):
        portal.post(reverse("classes:admin_category_create"), {"name": "Ceramics", "slug": "ceramics", "sort_order": 3})

        response = admin_client.post(LIST, {"name": "Glass", "slug": "glass", "sort_order": 3}, format="json")

        assert response.status_code == 201
        made = Category.objects.get(slug="glass")
        screen = Category.objects.get(slug="ceramics")
        assert (made.sort_order, made.guild_id, made.hero_image.name) == (
            screen.sort_order,
            screen.guild_id,
            screen.hero_image.name,
        )
        assert response.json()["id"] == made.pk
        assert response.json()["classes"] == 0

    def it_starts_sort_order_where_the_screen_does(admin_client: APIClient):
        response = admin_client.post(LIST, {"name": "Glass", "slug": "glass"}, format="json")

        assert response.status_code == 201
        assert response.json()["sort_order"] == 0

    @pytest.mark.parametrize(
        ("body", "field"),
        [
            ({"slug": "glass"}, "name"),
            ({"name": "Glass"}, "slug"),
            ({"name": "Glass", "slug": "not a slug"}, "slug"),
            ({"name": "Glass", "slug": "glass", "sort_order": -1}, "sort_order"),
            ({"name": "Woodworking", "slug": "glass"}, "name"),
            ({"name": "Glass", "slug": "woodworking"}, "slug"),
        ],
    )
    def it_refuses_what_the_screen_refuses_with_its_message(
        admin_client: APIClient, woodworking: Category, body: dict[str, Any], field: str
    ):
        form = CategoryForm({"name": "", "slug": "", "sort_order": 0, **body})
        assert not form.is_valid()

        response = admin_client.post(LIST, body, format="json")

        assert response.status_code == 400
        assert response.json()[field] == form.errors[field]
        assert Category.objects.count() == 1

    @pytest.mark.parametrize(
        "body",
        [
            {"name": "Glass", "slug": "glass", "sort_order": "first"},
            {"name": ["Glass"], "slug": "glass"},
            {"name": "Glass", "slug": {"x": 1}},
        ],
    )
    def it_refuses_a_value_of_the_wrong_json_type(admin_client: APIClient, body: dict[str, Any]):
        response = admin_client.post(LIST, body, format="json")

        assert response.status_code == 400
        assert not Category.objects.exists()

    def it_refuses_a_field_the_screen_does_not_have(admin_client: APIClient):
        response = admin_client.post(LIST, {"name": "Glass", "slug": "glass", "guild": 1}, format="json")

        assert response.status_code == 400
        assert response.json() == {"guild": [NOT_WRITABLE]}

    def it_refuses_a_body_that_is_not_an_object(admin_client: APIClient):
        response = admin_client.post(LIST, ["Glass"], format="json")

        assert response.status_code == 400
        assert response.json() == {"non_field_errors": [NOT_AN_OBJECT]}


def describe_changing():
    def it_changes_only_the_fields_sent(admin_client: APIClient, woodworking: Category):
        response = admin_client.patch(_one(woodworking), {"name": "Wood Shop"}, format="json")

        assert response.status_code == 200
        woodworking.refresh_from_db()
        assert (woodworking.name, woodworking.slug, woodworking.sort_order) == ("Wood Shop", "woodworking", 2)

    def it_keeps_the_hero_photo(admin_client: APIClient, woodworking: Category):
        admin_client.put(_hero(woodworking), {"image": _upload()}, format="multipart")
        photo = Category.objects.get(pk=woodworking.pk).hero_image.name

        admin_client.patch(_one(woodworking), {"sort_order": 5}, format="json")

        assert Category.objects.get(pk=woodworking.pk).hero_image.name == photo

    def it_refuses_another_class_types_slug(admin_client: APIClient, woodworking: Category):
        CategoryFactory(name="Ceramics", slug="ceramics")

        response = admin_client.patch(_one(woodworking), {"slug": "ceramics"}, format="json")

        assert response.status_code == 400
        assert list(response.json()) == ["slug"]
        woodworking.refresh_from_db()
        assert woodworking.slug == "woodworking"


def describe_deleting():
    def it_deletes_one_no_class_is_filed_under(admin_client: APIClient, woodworking: Category):
        response = admin_client.delete(_one(woodworking))

        assert response.status_code == 204
        assert not Category.objects.filter(pk=woodworking.pk).exists()

    @pytest.mark.parametrize(("classes", "words"), [(1, "1 class is"), (3, "3 classes are")])
    def it_refuses_one_classes_are_filed_under_naming_how_many(
        admin_client: APIClient, woodworking: Category, classes: int, words: str
    ):
        for _ in range(classes):
            ClassOfferingFactory(category=woodworking)

        response = admin_client.delete(_one(woodworking))

        assert response.status_code == 409
        assert response.json() == {
            "detail": f"{words} filed under this Class Type, so it cannot be deleted. "
            "Move them to another Class Type first."
        }
        assert Category.objects.filter(pk=woodworking.pk).exists()

    def it_counts_a_class_whose_record_alone_is_filed_under_it(admin_client: APIClient, woodworking: Category):
        ClassRecord.objects.create(slug="lone-record", title="Lone Record", category=woodworking)

        response = admin_client.delete(_one(woodworking))

        assert response.status_code == 409
        assert response.json() == {"detail": CategoryInUse(1).message}
        assert Category.objects.filter(pk=woodworking.pk).exists()

    def it_deletes_one_a_class_is_only_also_listed_under_and_keeps_the_class(
        admin_client: APIClient, woodworking: Category
    ):
        offering = ClassOfferingFactory()
        offering.also_listed_under.add(woodworking)

        response = admin_client.delete(_one(woodworking))

        assert response.status_code == 204
        assert ClassOffering.objects.filter(pk=offering.pk).exists()
        assert not offering.also_listed_under.exists()


def describe_the_admin_screens_delete():
    def it_refuses_a_class_type_classes_are_filed_under_instead_of_failing(portal: Client, woodworking: Category):
        ClassOfferingFactory(category=woodworking)
        ClassOfferingFactory(category=woodworking)

        response = portal.post(reverse("classes:admin_category_delete", kwargs={"pk": woodworking.pk}))

        assert response.status_code == 302
        assert Category.objects.filter(pk=woodworking.pk).exists()
        assert [str(message) for message in get_messages(response.wsgi_request)] == [CategoryInUse(2).message]

    def it_still_deletes_one_nothing_is_filed_under(portal: Client, woodworking: Category):
        response = portal.post(reverse("classes:admin_category_delete", kwargs={"pk": woodworking.pk}))

        assert response.status_code == 302
        assert not Category.objects.filter(pk=woodworking.pk).exists()
        assert [str(message) for message in get_messages(response.wsgi_request)] == ["Category deleted."]


def describe_the_hero():
    def it_uploads_a_photo_with_no_crop_box(admin_client: APIClient, woodworking: Category):
        Category.objects.filter(pk=woodworking.pk).update(hero_crop_x=1, hero_crop_y=1, hero_crop_w=5, hero_crop_h=5)

        response = admin_client.put(_hero(woodworking), {"image": _upload()}, format="multipart")

        assert response.status_code == 200
        woodworking.refresh_from_db()
        assert woodworking.hero_image.name.startswith("classes/categories/")
        assert default_storage.exists(woodworking.hero_image.name)
        assert woodworking.hero_crop_box == (None, None, None, None)
        assert response.json() == {"image": response.json()["image"], "hero_crop": None}
        assert response.json()["image"].startswith("http")
        assert response.json()["image"].endswith(woodworking.hero_image.url)

    def it_removes_the_photo_it_replaces(
        admin_client: APIClient, woodworking: Category, django_capture_on_commit_callbacks
    ):
        admin_client.put(_hero(woodworking), {"image": _upload()}, format="multipart")
        old = Category.objects.get(pk=woodworking.pk).hero_image.name
        # The old file leaves storage once the row is written (#1821); a different name keeps the
        # check about the old file alone.
        renamed = SimpleUploadedFile("bench.png", _picture(), content_type="image/png")

        with django_capture_on_commit_callbacks(execute=True):
            admin_client.put(_hero(woodworking), {"image": renamed}, format="multipart")

        assert not default_storage.exists(old)
        assert Category.objects.get(pk=woodworking.pk).hero_image.name != old

    @pytest.mark.parametrize(
        "upload",
        [
            pytest.param(
                lambda: SimpleUploadedFile("notes.png", b"not a picture at all", content_type="image/png"),
                id="not-an-image",
            ),
        ],
    )
    def it_refuses_what_the_composer_refuses_with_its_message(
        admin_client: APIClient, woodworking: Category, upload: Any
    ):
        expected = image_upload_refusal(upload())
        assert expected is not None

        response = admin_client.put(_hero(woodworking), {"image": upload()}, format="multipart")

        assert response.status_code == 400
        assert response.json() == {"image": [expected]}
        woodworking.refresh_from_db()
        assert not woodworking.hero_image

    def it_refuses_a_request_with_no_file(admin_client: APIClient, woodworking: Category):
        response = admin_client.put(_hero(woodworking), {}, format="multipart")

        assert response.status_code == 400
        assert response.json() == {"image": [class_images.NO_FILE]}

    def it_takes_the_file_as_multipart_only(admin_client: APIClient, woodworking: Category):
        assert admin_client.put(_hero(woodworking), {"image": "x.png"}, format="json").status_code == 415

    def it_sets_a_crop_box(admin_client: APIClient, woodworking: Category):
        admin_client.put(_hero(woodworking), {"image": _upload()}, format="multipart")

        response = admin_client.patch(
            _hero(woodworking), {"hero_crop": {"x": 4, "y": 2, "w": 20, "h": 10}}, format="json"
        )

        assert response.status_code == 200
        assert response.json()["hero_crop"] == {"x": 4, "y": 2, "w": 20, "h": 10}
        woodworking.refresh_from_db()
        assert woodworking.hero_crop_box == (4, 2, 20, 10)
        assert woodworking.hero_object_position == "35.0% 23.3%"

    @pytest.mark.parametrize(
        ("box", "message"),
        [
            ({"x": 0, "y": 0, "w": 0, "h": 10}, class_images.CROP_NOT_POSITIVE),
            ({"x": -1, "y": 0, "w": 10, "h": 10}, class_images.CROP_NOT_POSITIVE),
            ({"x": 0, "y": 0, "w": 2**31, "h": 10}, class_images.CROP_MALFORMED),
            ({"x": 0, "y": 0, "w": 2**80, "h": 10}, class_images.CROP_MALFORMED),
        ],
    )
    def it_refuses_a_box_the_composer_refuses_and_keeps_the_one_it_had(
        admin_client: APIClient, woodworking: Category, box: dict[str, int], message: str
    ):
        Category.objects.filter(pk=woodworking.pk).update(hero_crop_x=1, hero_crop_y=1, hero_crop_w=5, hero_crop_h=5)

        response = admin_client.patch(_hero(woodworking), {"hero_crop": box}, format="json")

        assert response.status_code == 400
        assert response.json() == {"hero_crop": [message]}
        woodworking.refresh_from_db()
        assert woodworking.hero_crop_box == (1, 1, 5, 5)

    @pytest.mark.parametrize(
        "body",
        [{}, {"hero_crop": "0,0,10,10"}, {"hero_crop": {"x": 0, "y": 0, "w": "wide", "h": 10}}, {"hero_crop": None}],
    )
    def it_refuses_a_missing_box_or_one_of_the_wrong_json_type(
        admin_client: APIClient, woodworking: Category, body: dict[str, Any]
    ):
        response = admin_client.patch(_hero(woodworking), body, format="json")

        assert response.status_code == 400
        assert list(response.json()) == ["hero_crop"]
        if not body:
            assert response.json() == {"hero_crop": [REQUIRED]}

    def it_refuses_a_field_the_hero_does_not_have(admin_client: APIClient, woodworking: Category):
        response = admin_client.patch(
            _hero(woodworking), {"hero_crop": {"x": 0, "y": 0, "w": 5, "h": 5}, "card_focus": None}, format="json"
        )

        assert response.status_code == 400
        assert response.json() == {"card_focus": [NOT_WRITABLE]}

    def it_takes_a_box_the_size_of_the_whole_photo(admin_client: APIClient, woodworking: Category):
        admin_client.put(_hero(woodworking), {"image": _upload()}, format="multipart")

        response = admin_client.patch(
            _hero(woodworking), {"hero_crop": {"x": 0, "y": 0, "w": 40, "h": 30}}, format="json"
        )

        assert response.status_code == 200
        assert Category.objects.get(pk=woodworking.pk).hero_object_position == "50.0% 50.0%"

    @pytest.mark.parametrize(
        "box",
        [
            {"x": 0, "y": 0, "w": 41, "h": 10},
            {"x": 0, "y": 0, "w": 10, "h": 31},
            {"x": 35, "y": 0, "w": 10, "h": 10},
            {"x": 0, "y": 25, "w": 10, "h": 10},
            {"x": 0, "y": 0, "w": 1400, "h": 1400},
        ],
    )
    def it_refuses_a_box_past_the_photos_edges_and_keeps_the_one_it_had(
        admin_client: APIClient, woodworking: Category, box: dict[str, int]
    ):
        admin_client.put(_hero(woodworking), {"image": _upload()}, format="multipart")
        admin_client.patch(_hero(woodworking), {"hero_crop": {"x": 1, "y": 1, "w": 5, "h": 5}}, format="json")

        response = admin_client.patch(_hero(woodworking), {"hero_crop": box}, format="json")

        assert response.status_code == 400
        assert response.json() == {"hero_crop": [class_images.CROP_PAST_PHOTO.format(width=40, height=30)]}
        woodworking.refresh_from_db()
        assert woodworking.hero_crop_box == (1, 1, 5, 5)

    def it_refuses_a_box_on_a_class_type_with_no_photo(admin_client: APIClient, woodworking: Category):
        response = admin_client.patch(
            _hero(woodworking), {"hero_crop": {"x": 0, "y": 0, "w": 5, "h": 5}}, format="json"
        )

        assert response.status_code == 400
        assert response.json() == {"hero_crop": [class_images.CROP_NO_PHOTO]}
        woodworking.refresh_from_db()
        assert woodworking.hero_crop_box == (None, None, None, None)

    def it_refuses_a_box_on_a_photo_that_cannot_be_read(admin_client: APIClient, woodworking: Category):
        Category.objects.filter(pk=woodworking.pk).update(hero_image="classes/categories/gone-1796.png")

        response = admin_client.patch(
            _hero(woodworking), {"hero_crop": {"x": 0, "y": 0, "w": 5, "h": 5}}, format="json"
        )

        assert response.status_code == 400
        assert response.json() == {"hero_crop": [class_images.CROP_UNREADABLE_PHOTO]}

    def it_removes_the_photo_and_its_box(
        admin_client: APIClient, woodworking: Category, django_capture_on_commit_callbacks
    ):
        admin_client.put(_hero(woodworking), {"image": _upload()}, format="multipart")
        admin_client.patch(_hero(woodworking), {"hero_crop": {"x": 0, "y": 0, "w": 5, "h": 5}}, format="json")
        old = Category.objects.get(pk=woodworking.pk).hero_image.name

        with django_capture_on_commit_callbacks(execute=True):
            response = admin_client.delete(_hero(woodworking))

        assert response.status_code == 204
        woodworking.refresh_from_db()
        assert not woodworking.hero_image
        assert woodworking.hero_crop_box == (None, None, None, None)
        assert not default_storage.exists(old)

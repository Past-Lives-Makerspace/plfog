"""A class open to book keeps its own page while its stored state still says Retired."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.test import Client
from django.utils import timezone

from classes.factories import CategoryFactory, ClassOfferingFactory, ClassSessionFactory
from classes.models import ClassOffering, ClassRecord

pytestmark = pytest.mark.django_db

CLASS_PAGE = "/classes/picture-framing/"
CLASS_TYPE = "/classes/category/woodworking/"
CLASSES_HOST = "classes.pastlives.space"


@pytest.fixture(autouse=True)
def _hosts(settings) -> None:
    settings.ALLOWED_HOSTS = [CLASSES_HOST, "testserver"]
    settings.PUBLIC_HOSTS = [CLASSES_HOST]


def _sitemap(client: Client) -> str:
    """The classes host's sitemap; every other host leaves classes out."""
    return client.get("/sitemap.xml", HTTP_HOST=CLASSES_HOST, secure=True).content.decode()


@pytest.fixture
def stale_run() -> ClassOffering:
    """A run published while private, then opened by a write that skips ``save``: bookable, stored Retired."""
    run = ClassOfferingFactory(
        title="Picture Framing",
        slug="picture-framing-2027-01-09",
        category=CategoryFactory(slug="woodworking"),
        status=ClassOffering.Status.PENDING,
        is_private=True,
    )
    start = timezone.now() + timedelta(days=17)
    ClassSessionFactory(class_offering=run, starts_at=start, ends_at=start + timedelta(hours=4))
    run.status = ClassOffering.Status.PUBLISHED
    run.save(update_fields=["status"])
    ClassOffering.objects.filter(pk=run.pk).update(is_private=False)
    run.refresh_from_db()
    assert run.class_record.state == ClassRecord.State.RETIRED
    assert run.class_record.state_now() == ClassRecord.State.SCHEDULED
    return run


def describe_a_bookable_class_stored_as_retired():
    def it_links_its_own_page(stale_run: ClassOffering):
        assert stale_run.public_path == CLASS_PAGE

    def it_opens_from_the_catalog_card(client: Client, stale_run: ClassOffering):
        catalog = client.get(CLASS_TYPE).content.decode()

        assert f'<a class="cls-title" href="{CLASS_PAGE}">' in catalog
        assert client.get(CLASS_PAGE).status_code == 200

    def it_sends_its_old_run_address_to_its_own_page(client: Client, stale_run: ClassOffering):
        assert client.get(f"/classes/{stale_run.slug}/")["Location"] == CLASS_PAGE

    def it_stays_open_to_search(client: Client, stale_run: ClassOffering):
        assert client.get(CLASS_PAGE).context["class_indexable"] is True
        assert CLASS_PAGE in _sitemap(client)

    def it_answers_in_the_classes_api(client: Client, stale_run: ClassOffering):
        response = client.get("/api/v1/classes/picture-framing/")

        assert response.status_code == 200
        assert response.json()["url"].endswith(CLASS_PAGE)


def describe_a_bookable_class_marked_no_longer_offered():
    def it_still_goes_to_its_class_type_and_stays_out_of_search(client: Client, stale_run: ClassOffering):
        stale_run.class_record.mark_no_longer_offered(None)
        stale_run.refresh_from_db()

        assert stale_run.public_path == CLASS_TYPE
        assert client.get(CLASS_PAGE)["Location"] == CLASS_TYPE
        assert CLASS_PAGE not in _sitemap(client)
        assert client.get("/api/v1/classes/picture-framing/").status_code == 404


def describe_the_cost_of_the_check():
    def it_adds_no_query_for_a_class_stored_as_scheduled(stale_run: ClassOffering, django_assert_num_queries):
        stale_run.class_record.refresh_state()

        with django_assert_num_queries(0):
            assert stale_run.public_path == CLASS_PAGE

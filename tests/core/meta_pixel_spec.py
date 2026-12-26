"""BDD specs for the Meta Pixel on the public class site (classes.pastlives.space).

The pixel measures our Meta ads: who browsed a class, who started booking, who booked. It runs
only on the public class site's own pages, never on the member hub, the Django admin, the class
admin and teaching screens, a page whose address carries a secret token, or anywhere when
``META_PIXEL_ID`` is unset (dev and tests load nothing from Meta). It sends no personal data:
no advanced matching, and Meta's automatic configuration (button text, form scraping) is off.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from classes.factories import ClassOfferingFactory, ClassSessionFactory, RegistrationFactory
from classes.models import ClassOffering
from core.analytics import meta_pixel_serves

pytestmark = pytest.mark.django_db

CLASSES = "classes.pastlives.space"
PIXEL_ID = "1234567890"
FBEVENTS = "connect.facebook.net/en_US/fbevents.js"


@pytest.fixture(autouse=True)
def _hosts(settings) -> None:
    settings.ALLOWED_HOSTS = [CLASSES, "testserver"]
    settings.PUBLIC_HOSTS = [CLASSES]


@pytest.fixture
def pixel(settings) -> None:
    settings.META_PIXEL_ID = PIXEL_ID


@pytest.fixture
def offering() -> ClassOffering:
    offering = ClassOfferingFactory(title="Forge Basics", slug="forge-basics", status=ClassOffering.Status.PUBLISHED)
    start = timezone.now() + timedelta(days=5)
    ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + timedelta(hours=2))
    return offering


def _public(client: Client, path: str) -> str:
    return client.get(path, HTTP_HOST=CLASSES).content.decode()


def describe_the_meta_pixel_setting():
    def it_loads_nothing_from_meta_when_unset(client: Client, settings, offering: ClassOffering):
        settings.META_PIXEL_ID = ""

        body = _public(client, "/classes/")

        assert "facebook" not in body
        assert "fbq(" not in body

    def it_loads_the_pixel_once_on_the_class_list_when_set(client: Client, pixel: None, offering: ClassOffering):
        body = _public(client, "/classes/")

        assert body.count(FBEVENTS) == 1
        assert body.count(f"fbq('init', '{PIXEL_ID}')") == 1

    def it_loads_the_pixel_on_a_class_page(client: Client, pixel: None, offering: ClassOffering):
        assert FBEVENTS in _public(client, "/classes/forge-basics/")

    def it_sends_no_personal_data(client: Client, pixel: None, offering: ClassOffering):
        body = _public(client, "/classes/")

        # init takes the ID alone: a second argument would be advanced matching (email, phone...).
        assert f"fbq('init', '{PIXEL_ID}')" in body
        # Meta's automatic configuration reads button text and page metadata; it stays off.
        assert f"fbq('set', 'autoConfig', false, '{PIXEL_ID}')" in body
        # The pixel's own pushState PageView would send token addresses; ours checks them first.
        assert "fbq.disablePushState = true" in body


def describe_where_the_pixel_never_runs():
    def it_is_absent_from_a_class_page_on_the_members_host(client: Client, pixel: None, offering: ClassOffering):
        client.force_login(User.objects.create_user(username="maker", password="pw", email="maker@example.com"))

        body = client.get("/classes/forge-basics/").content.decode()

        assert FBEVENTS not in body

    def it_is_absent_from_the_member_hub(client: Client, pixel: None):
        client.force_login(User.objects.create_user(username="maker", password="pw", email="maker@example.com"))

        body = client.get("/feedback/").content.decode()

        assert FBEVENTS not in body

    def it_is_absent_from_the_django_admin(client: Client, pixel: None):
        client.force_login(User.objects.create_superuser(username="boss", email="boss@example.com", password="pw"))

        response = client.get("/admin/")

        assert response.status_code == 200
        assert FBEVENTS not in response.content.decode()

    def it_is_absent_from_a_self_serve_token_page(client: Client, pixel: None, offering: ClassOffering):
        registration = RegistrationFactory(class_offering=offering)

        response = client.get(f"/classes/my/{registration.self_serve_token}/", HTTP_HOST=CLASSES)

        assert response.status_code == 200
        assert FBEVENTS not in response.content.decode()

    def it_is_absent_from_the_class_admin_404_on_the_class_site(client: Client, pixel: None):
        response = client.get("/classes/admin/", HTTP_HOST=CLASSES)

        assert response.status_code == 404
        assert FBEVENTS not in response.content.decode()


def describe_meta_pixel_serves():
    def it_serves_the_public_class_pages():
        assert meta_pixel_serves("/classes/")
        assert meta_pixel_serves("/classes/forge-basics/")
        assert meta_pixel_serves("/classes/forge-basics/register/12/success/")
        assert meta_pixel_serves("/classes/gift-certificates/")

    def it_refuses_staff_screens():
        assert not meta_pixel_serves("/classes/admin/")
        assert not meta_pixel_serves("/classes/teach/classes/")
        assert not meta_pixel_serves("/classes/registrations/4/move/")

    def it_refuses_addresses_carrying_a_token():
        assert not meta_pixel_serves("/classes/my/abc123/")
        assert not meta_pixel_serves("/classes/review/abc123/")
        assert not meta_pixel_serves("/classes/gift-certificates/paid/abc123/")

    def it_refuses_everything_off_the_class_site():
        assert not meta_pixel_serves("/")
        assert not meta_pixel_serves("/account/")
        assert not meta_pixel_serves("/accounts/login/")
        assert not meta_pixel_serves("/shop/")


def describe_the_privacy_policy():
    def it_names_the_meta_pixel(client: Client):
        body = client.get("/privacy/").content.decode()

        assert "Meta Pixel" in body

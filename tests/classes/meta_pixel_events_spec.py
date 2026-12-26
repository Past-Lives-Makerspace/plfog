"""BDD specs for the Meta Pixel's events on the class site: ViewContent, InitiateCheckout, Purchase.

ViewContent fires on a class page, InitiateCheckout when the register form opens for a seat (not
the waitlist), and Purchase on the thank you page Stripe returns a buyer to, once per booking,
carrying what it cost. None renders without ``META_PIXEL_ID`` or off the class site's host.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from classes.factories import RegistrationFactory
from classes.models import ClassOffering, Registration
from tests.classes.seat_orders import CHECKOUT, checkout_session, order, paid_class, seats_on

pytestmark = pytest.mark.django_db

CLASSES = "classes.pastlives.space"
PIXEL_ID = "1234567890"
EVENT_TAG = '<script id="pl-meta-event" type="application/json">'


@pytest.fixture(autouse=True)
def _hosts(settings) -> None:
    settings.ALLOWED_HOSTS = [CLASSES, "testserver"]
    settings.PUBLIC_HOSTS = [CLASSES]


@pytest.fixture
def pixel(settings) -> None:
    settings.META_PIXEL_ID = PIXEL_ID


def _event(body: str) -> dict[str, Any] | None:
    """The page's one pixel event, or None."""
    if EVENT_TAG not in body:
        return None
    assert body.count(EVENT_TAG) == 1
    start = body.index(EVENT_TAG) + len(EVENT_TAG)
    return json.loads(body[start : body.index("</script>", start)])


def _get(client: Client, path: str) -> str:
    return client.get(path, HTTP_HOST=CLASSES).content.decode()


def _success_path(offering: ClassOffering) -> str:
    return reverse("classes:register_success", kwargs=offering.register_kwargs)


def _remember(client: Client, *rows: Registration) -> None:
    """What the register view does for the browser that made the rows."""
    session = client.session
    session["classes_registration_pks"] = [row.pk for row in rows]
    session.save()


def describe_view_content():
    def it_names_the_class_on_its_page(client: Client, pixel: None):
        offering = paid_class(title="Intro to Blacksmithing")

        event = _event(_get(client, offering.public_path))

        assert event == {
            "name": "ViewContent",
            "data": {
                "content_name": "Intro to Blacksmithing",
                "content_ids": [str(offering.pk)],
                "content_type": "product",
            },
            "drop_params": [],
        }

    def it_renders_nothing_without_the_setting(client: Client, settings):
        settings.META_PIXEL_ID = ""

        assert _event(_get(client, paid_class().public_path)) is None

    def it_renders_nothing_on_the_members_host(client: Client, pixel: None):
        offering = paid_class()
        client.force_login(User.objects.create_user(username="maker", password="pw", email="maker@example.com"))

        assert _event(client.get(offering.public_path).content.decode()) is None


def describe_initiate_checkout():
    def it_fires_when_the_register_form_opens(client: Client, pixel: None):
        offering = paid_class()

        event = _event(_get(client, offering.register_path))

        assert event is not None
        assert event["name"] == "InitiateCheckout"
        assert event["data"] == {
            "content_name": offering.title,
            "content_ids": [str(offering.pk)],
            "content_type": "product",
        }

    def it_stays_quiet_on_the_waitlist_form(client: Client, pixel: None):
        offering = paid_class(capacity=1)
        RegistrationFactory(class_offering=offering, status=Registration.Status.CONFIRMED)

        assert _event(_get(client, offering.register_path)) is None

    def it_stays_quiet_when_a_post_comes_back_with_errors(client: Client, pixel: None):
        offering = paid_class()

        body = client.post(offering.register_path, {"email": "not-an-email"}, HTTP_HOST=CLASSES).content.decode()

        assert _event(body) is None


def describe_purchase():
    def it_carries_what_the_booking_cost_once(client: Client, pixel: None):
        offering = paid_class(price_cents=4500)
        row = RegistrationFactory(
            class_offering=offering,
            status=Registration.Status.PENDING,
            stripe_session_id="cs_paid",
            amount_paid_cents=4500,
        )
        _remember(client, row)

        first = _event(_get(client, _success_path(offering) + f"?reg={row.self_serve_token}"))
        again = _event(_get(client, _success_path(offering) + f"?reg={row.self_serve_token}"))

        assert first == {
            "name": "Purchase",
            "data": {
                "content_name": offering.title,
                "content_ids": [str(offering.pk)],
                "content_type": "product",
                "num_items": 1,
                "value": 45.0,
                "currency": "USD",
            },
            # The seat's self-serve token leaves the address before Meta can read it.
            "drop_params": ["reg", "session_id"],
        }
        assert again is None

    def it_adds_up_every_seat_of_a_group_order(client: Client, pixel: None):
        seats_on()
        offering = paid_class(price_cents=4500)
        friend = {"first_name": "Jordan", "last_name": "Reyes", "email": "jordan.reyes@example.com"}
        with patch(CHECKOUT, return_value=checkout_session()):
            response = client.post(offering.register_path, order("me", friend), HTTP_HOST=CLASSES)
        assert response.status_code == 302

        event = _event(_get(client, _success_path(offering) + "?order=1"))

        assert event is not None
        assert event["name"] == "Purchase"
        assert event["data"]["num_items"] == 2
        assert event["data"]["value"] == 90.0

    def it_counts_a_free_seat_at_zero(client: Client, pixel: None):
        offering = paid_class(price_cents=0)
        row = RegistrationFactory(class_offering=offering, status=Registration.Status.CONFIRMED, amount_paid_cents=0)
        _remember(client, row)

        event = _event(_get(client, _success_path(offering)))

        assert event is not None
        assert event["data"]["value"] == 0.0

    def it_is_not_fired_for_a_browser_that_booked_nothing(client: Client, pixel: None):
        offering = paid_class()
        RegistrationFactory(class_offering=offering, status=Registration.Status.CONFIRMED, amount_paid_cents=4500)

        assert _event(_get(client, _success_path(offering))) is None

    def it_ignores_a_seat_on_the_waitlist(client: Client, pixel: None):
        offering = paid_class()
        row = RegistrationFactory(class_offering=offering, status=Registration.Status.WAITLISTED)
        _remember(client, row)

        assert _event(_get(client, _success_path(offering))) is None

    def it_writes_nothing_to_the_session_without_the_setting(client: Client, settings):
        settings.META_PIXEL_ID = ""
        offering = paid_class()
        row = RegistrationFactory(class_offering=offering, status=Registration.Status.CONFIRMED, amount_paid_cents=4500)
        _remember(client, row)

        assert _event(_get(client, _success_path(offering))) is None
        assert "meta_pixel_purchases" not in client.session

"""Price options through the classes APIs (#1842 part 2): set by an admin token, read by the website."""

from __future__ import annotations

from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from classes.authoring_api import WHOLE_CENTS
from classes.factories import CategoryFactory, InstructorFactory
from classes.forms import PRICE_FLOOR_MESSAGE, PRICE_OPTIONS_UNREADABLE
from classes.models import ClassOffering, ClassPriceOption
from classes.pricing import EVENTBRITE_REFUSAL
from tests.classes.price_options import options_class, signup
from tests.classes.seat_orders import paid_class

pytestmark = pytest.mark.django_db

MANAGE = "/api/v1/classes/manage/"
PUBLIC = "/api/v1/classes/"
WALNUT = {"name": "Walnut frame", "price_cents": 15000, "people": 2, "included": "Two canvases"}


@pytest.fixture
def api() -> APIClient:
    user = get_user_model().objects.create_superuser(username="api-admin", email="api-admin@example.com")
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=user).key}")
    return client


def _patch(api: APIClient, offering: ClassOffering, body: dict[str, Any]) -> Any:
    return api.patch(f"{MANAGE}{offering.pk}/", body, format="json")


def describe_managing_them():
    def it_creates_a_class_with_options_and_reads_them_back(api: APIClient):
        category = CategoryFactory(slug="painting")
        body = {
            "title": "Paint and Frame",
            "category": category.slug,
            "instructors": [InstructorFactory().pk],
            "price_cents": 10000,
            "standard_option_name": "Pine frame",
            "standard_option_included": "One canvas",
            "price_options": [WALNUT],
        }
        created = api.post(MANAGE, body, format="json")
        assert created.status_code == 201, created.json()
        [option] = created.json()["price_options"]
        assert option == {"id": option["id"], **WALNUT}
        assert created.json()["standard_option_name"] == "Pine frame"

    def it_replaces_the_list_keeping_ids_and_taking_the_rest_off_sale(api: APIClient):
        offering, walnut = options_class()
        gone = ClassPriceOption.objects.create(class_offering=offering, name="Oak frame", price_cents=12000)
        sent = [{"id": walnut.pk, **WALNUT, "price_cents": 16000}, {"name": "Gold frame", "price_cents": 20000}]
        response = _patch(api, offering, {"price_options": sent})
        assert response.status_code == 200, response.json()
        assert [(o["name"], o["price_cents"], o["people"]) for o in response.json()["price_options"]] == [
            ("Walnut frame", 16000, 2),
            ("Gold frame", 20000, 1),
        ]
        gone.refresh_from_db()
        assert gone.removed_at is not None

    def it_leaves_them_alone_when_not_sent(api: APIClient):
        offering, walnut = options_class()
        response = _patch(api, offering, {"capacity": 12})
        assert [o["id"] for o in response.json()["price_options"]] == [walnut.pk]

    @pytest.mark.parametrize(
        ("option", "message"),
        [
            ({**WALNUT, "price_cents": 50}, f"Walnut frame: {PRICE_FLOOR_MESSAGE}"),
            ({"price_cents": 15000}, "New option: Give this option a name."),
            ({"name": "Walnut frame"}, "Walnut frame: Set a price."),
            ({**WALNUT, "people": 11}, "Walnut frame: This class holds 10 people."),
            ({**WALNUT, "id": 999999}, PRICE_OPTIONS_UNREADABLE),
        ],
        ids=["under_the_floor", "no_name", "no_price", "bigger_than_the_class", "not_its_option"],
    )
    def it_answers_with_the_composers_own_refusal(api: APIClient, option: dict[str, Any], message: str):
        response = _patch(api, paid_class(capacity=10), {"price_options": [option]})
        assert response.status_code == 400
        assert response.json()["price_options"] == [message]

    @pytest.mark.parametrize("cents", ["150.00", True])
    def it_takes_whole_cents_only(api: APIClient, cents: Any):
        response = _patch(api, paid_class(), {"price_options": [{**WALNUT, "price_cents": cents}]})
        assert response.status_code == 400
        assert WHOLE_CENTS in str(response.json())

    def it_refuses_options_on_a_class_on_eventbrite(api: APIClient):
        response = _patch(api, paid_class(eventbrite_enabled=True), {"price_options": [WALNUT]})
        assert response.status_code == 400
        assert response.json()["price_options"] == [EVENTBRITE_REFUSAL]

    def it_says_what_each_person_on_the_roster_bought(api: APIClient):
        offering, walnut = options_class()
        signup(offering, walnut)
        [row] = api.get(f"{MANAGE}{offering.pk}/registrations/").json()["results"]
        assert (row["option_name"], row["places"]) == ("Walnut frame", 2)


def describe_reading_them_on_the_website():
    def it_gives_the_lowest_price_and_every_option(client: Client):
        offering, _walnut = options_class(sale_enabled=True, sale_kind="percent", sale_percent=10)
        [card] = client.get(PUBLIC).json()["results"]
        assert (card["price_cents"], card["sale_price_cents"], card["has_price_options"]) == (10000, 9000, True)
        [run] = client.get(f"{PUBLIC}{offering.class_record.slug}/").json()["runs"]
        assert [(o["name"], o["price_cents"], o["sale_price_cents"], o["people"]) for o in run["price_options"]] == [
            ("Pine frame", 10000, 9000, 1),
            ("Walnut frame", 15000, 13500, 2),
        ]

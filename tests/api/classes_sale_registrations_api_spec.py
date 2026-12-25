"""BDD specs for a class's sale and its registrations through the API (#1796).

``/api/v1/classes/manage/<id>/sale/`` starts, changes, reads and ends a class's sale with the sale
modal's own form, so the API refuses what the modal refuses, with its words. ``.../registrations/``
reads the class's roster and waitlist: the rows the admin Registrations page lists for the class, with
their answers, in sign-up order. Nothing here changes a registration. Who may call these is in
``classes_cms_api_gates_spec.py``. Every name and address here is made up.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from billing.models import PaymentRefund
from classes.authoring_api import NOT_WRITABLE, UNKNOWN_STATUS, WHOLE_CENTS
from classes.factories import ClassOfferingFactory, RegistrationFactory
from classes.forms import ClassSaleForm
from classes.models import ClassOffering, Registration, RegistrationAnswer, RegistrationQuestion
from core.integrations.eventbrite import EventbriteClient, EventbriteSync
from membership.models import Member
from tests.classes.eventbrite_listing_spec import FakeEventbrite, _listed

pytestmark = pytest.mark.django_db

LIST = "/api/v1/classes/manage/"
Status = Registration.Status


def _sale(offering: ClassOffering) -> str:
    return f"{LIST}{offering.pk}/sale/"


def _roster(offering: ClassOffering) -> str:
    return f"{LIST}{offering.pk}/registrations/"


@pytest.fixture
def portal(admin_member: Member) -> Client:
    """The same admin, signed in to the portal."""
    client = Client()
    client.force_login(admin_member.user)
    return client


@pytest.fixture
def offering() -> ClassOffering:
    return ClassOfferingFactory(title="Spoon Carving", price_cents=9500, status=ClassOffering.Status.PUBLISHED)


def _sale_fields(offering: ClassOffering) -> tuple[Any, ...]:
    offering.refresh_from_db()
    return (
        offering.sale_enabled,
        offering.sale_kind,
        offering.sale_percent,
        offering.sale_amount_cents,
        offering.sale_banner_text,
        offering.sale_allow_discount_codes,
    )


def _modal_errors(offering: ClassOffering, data: dict[str, Any]) -> Any:
    """What the sale modal's form says about ``data``, as the modal posts it."""
    form = ClassSaleForm({"sale_kind": "percent", "sale_banner_text": "", **data}, instance=offering)
    assert not form.is_valid()
    return form.errors


def describe_the_sale():
    def it_starts_a_percent_sale_as_the_modal_does(admin_client: APIClient, portal: Client, offering: ClassOffering):
        twin = ClassOfferingFactory(title="Bowl Turning", price_cents=9500, status=ClassOffering.Status.PUBLISHED)
        portal.post(
            reverse("classes:teach_class_sale", kwargs={"pk": twin.pk}),
            {"sale_kind": "percent", "sale_percent": "20", "sale_banner_text": "Spring sale"},
        )

        response = admin_client.put(
            _sale(offering),
            {"sale_kind": "percent", "sale_percent": 20, "sale_banner_text": "Spring sale"},
            format="json",
        )

        assert response.status_code == 200
        assert _sale_fields(offering) == _sale_fields(twin)
        assert response.json() == {
            "on_sale": True,
            "sale_kind": "percent",
            "sale_percent": 20,
            "sale_amount_cents": None,
            "sale_banner_text": "Spring sale",
            "sale_allow_discount_codes": False,
            "price_cents": 9500,
            "sale_price_cents": 7600,
            "savings": "20% off",
        }

    def it_starts_a_fixed_sale_in_whole_cents_with_the_standard_banner(
        admin_client: APIClient, offering: ClassOffering
    ):
        response = admin_client.put(
            _sale(offering),
            {
                "sale_kind": "fixed",
                "sale_amount_cents": 1550,
                "sale_banner_text": "",
                "sale_allow_discount_codes": True,
            },
            format="json",
        )

        assert response.status_code == 200
        offering.refresh_from_db()
        assert (offering.sale_amount_cents, offering.sale_price_cents) == (1550, 7950)
        assert offering.sale_allow_discount_codes is True
        assert offering.sale_banner_text == ClassSaleForm(instance=offering).instance.sale_banner_display
        assert response.json()["savings"] == "$15.50 off"

    def it_changes_a_running_sale_keeping_the_fields_left_out(admin_client: APIClient, offering: ClassOffering):
        admin_client.put(
            _sale(offering), {"sale_kind": "percent", "sale_percent": 20, "sale_banner_text": "Spring"}, format="json"
        )

        response = admin_client.put(_sale(offering), {"sale_percent": 30}, format="json")

        assert response.status_code == 200
        offering.refresh_from_db()
        assert (offering.sale_percent, offering.sale_banner_text, offering.sale_kind) == (30, "Spring", "percent")

    @pytest.mark.parametrize("step", ["start", "end"])
    def it_leaves_a_listed_class_for_the_eventbrite_retry_tick_as_the_modal_does(admin_client: APIClient, step: str):
        fake = FakeEventbrite()
        listed = _listed(price_cents=9500, sale_enabled=step == "end", sale_percent=20)

        with patch.object(EventbriteClient, "from_settings", return_value=fake):
            if step == "start":
                response = admin_client.put(_sale(listed), {"sale_kind": "percent", "sale_percent": 20}, format="json")
            else:
                response = admin_client.delete(_sale(listed))

        assert response.status_code in (200, 204)
        listed.refresh_from_db()
        assert fake.calls == []
        assert listed.eventbrite_sync_state == ClassOffering.EventbriteSyncState.PENDING
        assert listed.eventbrite_sync_error == EventbriteSync.EDIT_SAVED
        assert listed.sale_enabled is (step == "start")

    @pytest.mark.parametrize(
        ("body", "field", "modal"),
        [
            ({"sale_percent": 100}, "sale_percent", {"sale_percent": "100"}),
            ({"sale_percent": 0}, "sale_percent", {"sale_percent": "0"}),
            ({"sale_percent": None}, "sale_percent", {}),
            ({"sale_percent": -10}, "sale_percent", {"sale_percent": "-10"}),
            (
                {"sale_kind": "fixed", "sale_amount_cents": 9500},
                "sale_amount_cents",
                {"sale_kind": "fixed", "sale_amount_cents": "95.00"},
            ),
            (
                {"sale_kind": "fixed", "sale_amount_cents": -100},
                "sale_amount_cents",
                {"sale_kind": "fixed", "sale_amount_cents": "-1.00"},
            ),
            (
                {"sale_kind": "fixed", "sale_amount_cents": 2**40},
                "sale_amount_cents",
                {"sale_kind": "fixed", "sale_amount_cents": str(Decimal(2**40) / 100)},
            ),
            ({"sale_kind": "fixed", "sale_amount_cents": None}, "sale_amount_cents", {"sale_kind": "fixed"}),
            (
                {"sale_kind": "fixed", "sale_amount_cents": 9480},
                "sale_amount_cents",
                {"sale_kind": "fixed", "sale_amount_cents": "94.80"},
            ),
        ],
    )
    def it_refuses_what_the_modal_refuses_with_its_message_and_saves_nothing(
        admin_client: APIClient, offering: ClassOffering, body: dict[str, Any], field: str, modal: dict[str, Any]
    ):
        before = _sale_fields(offering)
        expected = _modal_errors(offering, modal)

        response = admin_client.put(_sale(offering), body, format="json")

        assert response.status_code == 400
        assert response.json() == {field: expected[field]}
        assert _sale_fields(offering) == before

    def it_refuses_a_sale_on_a_class_with_no_price(admin_client: APIClient):
        free = ClassOfferingFactory(price_cents=0)

        response = admin_client.put(_sale(free), {"sale_percent": 20}, format="json")

        assert response.status_code == 400
        assert response.json() == {"non_field_errors": ["Set a price before putting this class on sale."]}

    @pytest.mark.parametrize("amount", ["15.00", 15.5, True])
    def it_refuses_an_amount_that_is_not_whole_cents(admin_client: APIClient, offering: ClassOffering, amount: Any):
        response = admin_client.put(_sale(offering), {"sale_kind": "fixed", "sale_amount_cents": amount}, format="json")

        assert response.status_code == 400
        assert response.json() == {"sale_amount_cents": [WHOLE_CENTS]}

    @pytest.mark.parametrize(
        "body",
        [{"sale_kind": "half"}, {"sale_percent": "twenty"}, {"sale_allow_discount_codes": "maybe"}, ["percent"]],
    )
    def it_refuses_a_value_of_the_wrong_json_type(admin_client: APIClient, offering: ClassOffering, body: Any):
        response = admin_client.put(_sale(offering), body, format="json")

        assert response.status_code == 400
        assert _sale_fields(offering)[0] is False

    @pytest.mark.parametrize("field", ["sale_enabled", "price_cents"])
    def it_refuses_a_field_the_modal_does_not_have(admin_client: APIClient, offering: ClassOffering, field: str):
        response = admin_client.put(_sale(offering), {"sale_percent": 20, field: 100}, format="json")

        assert response.status_code == 400
        assert response.json() == {field: [NOT_WRITABLE]}

    def it_reads_the_sale(admin_client: APIClient, offering: ClassOffering):
        response = admin_client.get(_sale(offering))

        assert response.status_code == 200
        assert response.json()["on_sale"] is False
        assert response.json()["sale_price_cents"] == 9500

    def it_ends_the_sale_keeping_its_amounts_for_next_time(
        admin_client: APIClient, portal: Client, offering: ClassOffering
    ):
        twin = ClassOfferingFactory(price_cents=9500)
        for target in (offering, twin):
            admin_client.put(_sale(target), {"sale_kind": "percent", "sale_percent": 20}, format="json")
        portal.post(reverse("classes:teach_class_sale", kwargs={"pk": twin.pk}), {"action": "off"})

        response = admin_client.delete(_sale(offering))

        assert response.status_code == 204
        assert _sale_fields(offering) == _sale_fields(twin)
        assert offering.sale_price_cents == 9500
        assert admin_client.put(_sale(offering), {}, format="json").json()["sale_price_cents"] == 7600

    def it_answers_404_for_no_such_class(admin_client: APIClient):
        assert admin_client.put(f"{LIST}987654/sale/", {"sale_percent": 20}, format="json").status_code == 404
        assert admin_client.delete(f"{LIST}987654/sale/").status_code == 404


def _registered(offering: ClassOffering, status: str, days_ago: int, **kwargs: Any) -> Registration:
    row = RegistrationFactory(class_offering=offering, status=status, **kwargs)
    Registration.objects.filter(pk=row.pk).update(registered_at=timezone.now() - timedelta(days=days_ago))
    row.refresh_from_db()
    return row


@pytest.fixture
def question() -> RegistrationQuestion:
    return RegistrationQuestion.objects.create(prompt="How did you hear about us?")


def describe_the_registrations():
    def it_lists_the_rows_the_admin_registrations_page_lists_for_the_class(
        admin_client: APIClient, portal: Client, offering: ClassOffering
    ):
        rows = [
            _registered(offering, Status.CONFIRMED, 5),
            _registered(offering, Status.WAITLISTED, 4),
            _registered(offering, Status.CANCELLED, 3),
            _registered(offering, Status.REFUNDED, 2),
            _registered(offering, Status.PENDING, 1),
        ]
        _registered(ClassOfferingFactory(), Status.CONFIRMED, 1)

        page = portal.get(reverse("classes:admin_registrations"), {"class": offering.pk}).context["page"]
        response = admin_client.get(_roster(offering))

        assert response.status_code == 200
        assert sorted(row["id"] for row in response.json()["results"]) == sorted(row.pk for row in page)
        assert [row["id"] for row in response.json()["results"]] == [row.pk for row in rows]
        assert response.json()["count"] == 5

    def it_gives_each_row_its_answers_status_seat_and_what_it_paid(
        admin_client: APIClient, offering: ClassOffering, question: RegistrationQuestion
    ):
        row = _registered(
            offering,
            Status.CONFIRMED,
            2,
            first_name="Robin",
            last_name="Example",
            email="robin@example.com",
            amount_paid_cents=9500,
        )
        RegistrationAnswer.objects.create(registration=row, question=question, answer_text="A friend")
        PaymentRefund.objects.create(registration=row, amount_cents=2000, status=PaymentRefund.Status.SUCCEEDED)
        waiting = _registered(offering, Status.WAITLISTED, 1)

        results = admin_client.get(_roster(offering)).json()["results"]

        assert results[0] == {
            "id": row.pk,
            "order_number": row.order_number,
            "status": "confirmed",
            "holds_seat": True,
            "first_name": "Robin",
            "last_name": "Example",
            "email": "robin@example.com",
            "member": None,
            "option_name": "",
            "places": 1,
            "paid_cents": 7500,
            "answers": [{"question": question.pk, "prompt": "How did you hear about us?", "answer": "A friend"}],
            "registered_at": results[0]["registered_at"],
        }
        assert (results[1]["id"], results[1]["holds_seat"], results[1]["answers"]) == (waiting.pk, False, [])

    def it_gives_the_waitlist_in_the_order_it_is_offered_seats(admin_client: APIClient, offering: ClassOffering):
        last = _registered(offering, Status.WAITLISTED, 1)
        first = _registered(offering, Status.WAITLISTED, 9)
        middle = _registered(offering, Status.WAITLISTED, 5)
        _registered(offering, Status.CONFIRMED, 20)

        response = admin_client.get(_roster(offering), {"status": "waitlisted"})

        assert response.status_code == 200
        ids = [row["id"] for row in response.json()["results"]]
        assert ids == [first.pk, middle.pk, last.pk]
        assert [Registration.objects.get(pk=pk).waitlist_position for pk in ids] == [1, 2, 3]

    def it_refuses_a_status_that_is_not_one(admin_client: APIClient, offering: ClassOffering):
        response = admin_client.get(_roster(offering), {"status": "lost"})

        assert response.status_code == 400
        assert response.json() == {
            "status": [UNKNOWN_STATUS.format(status="lost", choices=", ".join(Registration.Status.values))]
        }

    def it_reads_in_the_same_number_of_queries_however_many_rows(
        admin_client: APIClient, offering: ClassOffering, question: RegistrationQuestion
    ):
        def add(count: int) -> None:
            for _ in range(count):
                row = _registered(offering, Status.CONFIRMED, 1, amount_paid_cents=9500)
                RegistrationAnswer.objects.create(registration=row, question=question, answer_text="Walking by")
                PaymentRefund.objects.create(registration=row, amount_cents=100, status=PaymentRefund.Status.SUCCEEDED)

        add(2)
        with CaptureQueriesContext(connection) as few:
            admin_client.get(_roster(offering))
        add(8)
        with CaptureQueriesContext(connection) as many:
            response = admin_client.get(_roster(offering))

        assert len(response.json()["results"]) == 10
        assert len(many) == len(few)

    def it_pages_fifty_at_a_time(admin_client: APIClient, offering: ClassOffering):
        Registration.objects.bulk_create(
            [
                Registration(
                    class_offering=offering,
                    first_name="Pat",
                    last_name=f"Example {n}",
                    email=f"pat{n}@example.com",
                    self_serve_token=f"token-1796-{n}",
                    order_number=f"PL-1796-{n:02d}",
                    status=Status.CANCELLED,
                )
                for n in range(51)
            ]
        )

        first = admin_client.get(_roster(offering)).json()

        assert (first["count"], len(first["results"])) == (51, 50)
        assert first["next"] is not None

    def it_changes_no_registration_and_logs_nobodys_details(
        admin_client: APIClient, offering: ClassOffering, caplog: pytest.LogCaptureFixture
    ):
        row = _registered(offering, Status.WAITLISTED, 1, email="robin@example.com", first_name="Robin")
        before = Registration.objects.filter(pk=row.pk).values().get()

        with caplog.at_level(logging.DEBUG):
            admin_client.get(_roster(offering))
            admin_client.get(_roster(offering), {"status": "waitlisted"})

        assert Registration.objects.filter(pk=row.pk).values().get() == before
        assert "robin@example.com" not in caplog.text

    def it_answers_404_for_no_such_class(admin_client: APIClient):
        assert admin_client.get(f"{LIST}987654/registrations/").status_code == 404

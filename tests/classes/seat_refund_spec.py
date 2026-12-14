"""One seat of a paid group order (#1671 part 1): refunded or cancelled alone, the money back to the buyer.

Also the attendee's own side: their page names who booked them, and they sign their own waiver and answer
their own questions there; the buyer signs only their own.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from django.core import mail
from django.urls import reverse

from billing.refunds import issue_refund
from classes.eventbrite_finish import needs_finishing
from classes.models import ClassOffering, Registration, Waiver
from classes.webhook_handlers import handle_checkout_session_completed
from tests.classes.seat_orders import (
    BUYER,
    CHECKOUT,
    JORDAN,
    SAM,
    checkout_session,
    order,
    paid_class,
    paid_event,
    seats_on,
)

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def stripe_refund() -> Any:
    with patch("billing.stripe_utils.create_refund") as mocked:
        mocked.side_effect = lambda **kwargs: {"id": "re_seat", "status": "succeeded", "amount": kwargs["amount_cents"]}
        yield mocked


def _paid_order(client: Any) -> tuple[ClassOffering, list[Registration]]:
    """Kristen pays for herself, Jordan and Sam in one Checkout."""
    seats_on()
    offering = paid_class()
    with patch(CHECKOUT, return_value=checkout_session()) as mock_checkout:
        client.post(offering.register_path, order("me", JORDAN, SAM))
    handle_checkout_session_completed(paid_event(mock_checkout))
    mail.outbox.clear()
    return offering, list(offering.registrations.order_by("pk"))


def describe_one_seats_money():
    def it_refunds_one_seats_share_to_the_buyer_and_keeps_the_others(
        client: Any, stripe_refund: Any, django_capture_on_commit_callbacks: Any
    ):
        offering, (buyer, jordan, sam) = _paid_order(client)
        with django_capture_on_commit_callbacks(execute=True):
            issue_refund(jordan, reason="Jordan can't make it")

        kwargs = stripe_refund.call_args.kwargs
        assert kwargs["amount_cents"] == 4500 and kwargs["payment_intent_id"] == "pi_order"
        jordan.refresh_from_db()
        assert jordan.status == Registration.Status.REFUNDED and jordan.refundable_cents == 0
        assert {row.status for row in (Registration.objects.get(pk=buyer.pk), Registration.objects.get(pk=sam.pk))} == {
            Registration.Status.CONFIRMED
        }
        assert offering.spots_remaining == 4
        assert [m.to for m in mail.outbox if "refund" in m.subject.lower()] == [[BUYER["email"]]]

    def it_refunds_the_buyer_when_an_attendee_cancels_their_own_seat(
        client: Any, stripe_refund: Any, django_capture_on_commit_callbacks: Any
    ):
        offering, (_buyer, jordan, _sam) = _paid_order(client)
        page = reverse("classes:my_registration", args=[jordan.self_serve_token])
        with django_capture_on_commit_callbacks(execute=True):
            client.post(f"{page}cancel/")
        response = client.get(page)

        assert "Your registration is cancelled. Kristen gets the refund." in response.content.decode()
        assert stripe_refund.call_args.kwargs["amount_cents"] == 4500
        assert offering.registrations.filter(status=Registration.Status.CONFIRMED).count() == 2


def describe_the_attendees_page():
    def it_names_who_booked_the_seat_and_who_gets_a_refund(client: Any):
        _offering, (_buyer, jordan, _sam) = _paid_order(client)
        body = client.get(reverse("classes:my_registration", args=[jordan.self_serve_token])).content.decode()
        assert "booked by Kristen Alvarez" in body
        assert "the class is refunded to Kristen" in body

    def it_asks_the_attendee_for_their_own_waiver_until_they_sign_it(client: Any):
        _offering, (buyer, jordan, _sam) = _paid_order(client)
        assert needs_finishing(jordan) and not needs_finishing(buyer)
        page = reverse("classes:my_registration", args=[jordan.self_serve_token])
        assert 'name="liability_signature"' in client.get(page).content.decode()

        response = client.post(
            reverse("classes:my_registration_finish", args=[jordan.self_serve_token]),
            {"liability_signature": "Jordan Reyes", "accepts_liability": "on"},
            follow=True,
        )

        assert "You&#x27;re all set. Your waiver is signed." in response.content.decode()
        waiver = Waiver.objects.get(registration=jordan)
        assert (waiver.signature_text, waiver.signed_for) == ("Jordan Reyes", "")
        assert not needs_finishing(jordan)

    def it_keeps_the_invite_only_guard_on_an_attendees_account(client: Any):
        _offering, (_buyer, jordan, _sam) = _paid_order(client)
        with patch("classes.eventbrite_orders.ensure_account_for_registration") as ensure:
            client.post(
                reverse("classes:my_registration_finish", args=[jordan.self_serve_token]),
                {"liability_signature": "Jordan Reyes", "accepts_liability": "on", "create_account": "on"},
            )
        assert ensure.call_args.kwargs == {"despite_invite_only": False}

    def it_offers_no_finish_form_before_the_order_is_paid(client: Any):
        seats_on()
        offering = paid_class()
        with patch(CHECKOUT, return_value=checkout_session()):
            client.post(offering.register_path, order(JORDAN))
        assert not needs_finishing(offering.registrations.get())

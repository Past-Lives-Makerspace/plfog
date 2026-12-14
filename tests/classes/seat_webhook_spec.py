"""Paying a group order (#1671 part 1): one Checkout settles every seat exactly once, from its webhook.

Each seat is booked its own share of the one charge, each attendee gets their own confirmation and link,
the buyer one receipt with every seat and the total and no attendee's link, and a Checkout that dies
releases every seat it held. A seat the payment cannot be given is alerted alone; the others stand.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.core import mail

from billing.models import Credit
from classes.factories import RegistrationFactory
from classes.models import ClassOffering, CmsActivity, Registration
from classes.webhook_handlers import (
    apply_paid_class_session,
    handle_checkout_session_async_payment_failed,
    handle_checkout_session_completed,
    handle_checkout_session_expired,
)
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


def _place(client: Any, *rows: Any, **extra: str) -> tuple[ClassOffering, dict[str, Any]]:
    """Place an order on a fresh class and return the class and the paid event Stripe would send."""
    offering = paid_class()
    with patch(CHECKOUT, return_value=checkout_session()) as mock_checkout:
        client.post(offering.register_path, order(*rows, **extra))
    mail.outbox.clear()
    return offering, paid_event(mock_checkout)


def _rows(offering: ClassOffering) -> list[Registration]:
    return list(offering.registrations.order_by("pk"))


def _to(address: str) -> list[Any]:
    return [message for message in mail.outbox if message.to == [address]]


def _html(message: Any) -> str:
    return str(message.alternatives[0][0])


def describe_paying_an_order():
    def it_confirms_every_seat_and_books_each_its_own_share(client: Any):
        seats_on()
        offering, event = _place(client, "me", JORDAN, SAM)
        handle_checkout_session_completed(event)

        rows = _rows(offering)
        assert {row.status for row in rows} == {Registration.Status.CONFIRMED}
        assert [row.amount_paid_cents for row in rows] == [4500, 4500, 4500]
        assert {row.stripe_payment_id for row in rows} == {"pi_order"}
        assert offering.spots_remaining == 3

    def it_emails_each_attendee_their_own_confirmation_and_link(client: Any):
        seats_on()
        offering, event = _place(client, "me", JORDAN, SAM)
        handle_checkout_session_completed(event)
        buyer, jordan, sam = _rows(offering)

        for row in (jordan, sam):
            (confirmation,) = _to(row.email)
            assert confirmation.subject == "You're confirmed for Intro to Blacksmithing"
            assert "Kristen Alvarez booked this seat for you." in confirmation.body
            assert "sign your waiver and answer the class questions" in confirmation.body
            assert f"/classes/my/{row.self_serve_token}/" in confirmation.body
            assert "You paid" not in confirmation.body and "Sign Your Waiver" in _html(confirmation)
        mine = [m for m in _to(BUYER["email"]) if m.subject.startswith("You're confirmed")]
        assert len(mine) == 1 and "booked this seat for you" not in mine[0].body

    def it_sends_the_buyer_one_receipt_with_every_seat_and_the_total_and_no_attendee_link(client: Any):
        seats_on()
        offering, event = _place(client, "me", JORDAN, SAM)
        handle_checkout_session_completed(event)
        buyer, jordan, sam = _rows(offering)

        (receipt,) = [m for m in _to(BUYER["email"]) if m.subject.startswith("Your receipt")]
        assert receipt.subject == "Your receipt: Intro to Blacksmithing, 3 seats"
        html = _html(receipt)
        for name in ("Kristen Alvarez (you)", "Jordan Reyes", "Sam Okafor"):
            assert name in html and name in receipt.body
        assert "Class &times; 3" in html and "$135.00" in html
        for message in _to(BUYER["email"]):
            for row in (jordan, sam):
                assert row.self_serve_token not in message.body + _html(message)

    def it_reads_the_receipts_seats_in_one_query(client: Any, django_assert_max_num_queries: Any):
        seats_on()
        offering, event = _place(client, "me", JORDAN, SAM)
        handle_checkout_session_completed(event)
        rows = list(Registration.objects.filter(stripe_session_id="cs_order").select_related("gift", "class_offering"))
        from classes.emails import order_receipt_context

        with django_assert_max_num_queries(4):
            order_receipt_context(rows)

    def it_settles_nothing_twice_when_stripe_delivers_again(client: Any):
        seats_on()
        offering, event = _place(client, "me", JORDAN, SAM)
        handle_checkout_session_completed(event)
        sent = len(mail.outbox)
        handle_checkout_session_completed(event)
        assert apply_paid_class_session(
            event["data"]["object"]["metadata"]["registration_id"], event["data"]["object"]
        ) == ("ignored")
        assert len(mail.outbox) == sent
        assert [row.amount_paid_cents for row in _rows(offering)] == [4500, 4500, 4500]

    def it_confirms_the_whole_order_from_any_seat_the_sweep_asks_about(client: Any):
        seats_on()
        offering, event = _place(client, JORDAN, SAM)
        sam = _rows(offering)[1]
        assert apply_paid_class_session(sam.pk, event["data"]["object"]) == "confirmed"
        assert {row.status for row in _rows(offering)} == {Registration.Status.CONFIRMED}

    def it_sends_a_gift_row_the_gift_email(client: Any):
        seats_on(gifts=True)
        offering, event = _place(client, "me", {**SAM, "gift": True, "message": "Wear boots."})
        handle_checkout_session_completed(event)
        (gift_email,) = _to(SAM["email"])
        assert gift_email.subject == "Kristen gave you a class: Intro to Blacksmithing"
        assert "Wear boots." in _html(gift_email) and "Sign Your Waiver" in _html(gift_email)

    def it_settles_each_seats_share_of_the_buyers_credit(client: Any):
        seats_on()
        user = User.objects.create_user(username="kristen", email=BUYER["email"], first_name="Kristen")
        member = user.member  # type: ignore[attr-defined]
        Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=10000, member=member, kind=Credit.Kind.REDEEMED)
        client.force_login(user)
        offering, event = _place(client, "me", JORDAN, SAM, use_credit="on", credit_shown_cents="10000")
        handle_checkout_session_completed(event)

        rows = _rows(offering)
        assert [row.credit_cents for row in rows] == [3334, 3333, 3333]
        assert [row.amount_paid_cents for row in rows] == [4500, 4500, 4500]
        assert [row.payment_due_cents for row in rows] == [0, 0, 0]
        assert Credit.objects.dollar_balance(member) == 0

    def it_alerts_the_one_seat_it_cannot_give_and_confirms_the_rest(client: Any):
        seats_on()
        offering, event = _place(client, "me", JORDAN, SAM)
        jordan = _rows(offering)[1]
        jordan.release_hold(reason="expired")
        RegistrationFactory(class_offering=offering, email=JORDAN["email"], status=Registration.Status.CONFIRMED)

        handle_checkout_session_completed(event)

        jordan.refresh_from_db()
        assert jordan.status == Registration.Status.CANCELLED
        orphan = CmsActivity.objects.get(kind=CmsActivity.Kind.DUPLICATE_PAYMENT, registration=jordan)
        assert orphan.payload["amount_cents"] == 4500
        others = offering.registrations.filter(stripe_session_id="cs_order").exclude(pk=jordan.pk)
        assert {row.status for row in others} == {Registration.Status.CONFIRMED}


def describe_a_checkout_that_dies():
    def it_releases_every_seat_when_the_checkout_expires(client: Any):
        seats_on()
        offering, event = _place(client, "me", JORDAN, SAM)
        handle_checkout_session_expired(event)
        assert {row.status for row in _rows(offering)} == {Registration.Status.CANCELLED}
        assert offering.spots_remaining == 6

    def it_releases_every_seat_when_a_delayed_payment_fails(client: Any):
        seats_on()
        offering, event = _place(client, JORDAN, SAM)
        handle_checkout_session_async_payment_failed(event)
        assert {row.status for row in _rows(offering)} == {Registration.Status.CANCELLED}

    def it_leaves_a_seat_that_moved_to_a_newer_checkout(client: Any):
        seats_on()
        offering, event = _place(client, JORDAN, SAM)
        sam = _rows(offering)[1]
        Registration.objects.filter(pk=sam.pk).update(stripe_session_id="cs_newer")
        handle_checkout_session_expired(event)
        sam.refresh_from_db()
        assert sam.status == Registration.Status.PENDING

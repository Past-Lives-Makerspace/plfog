"""The refund modal on a signup credit paid part or all of (#1490 part 4b): Send it back and the split."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.urls import reverse
from django.utils import timezone

from billing.models import Credit, PaymentRefund
from classes.factories import RegistrationFactory
from classes.models import Registration
from membership.models import Member

pytestmark = pytest.mark.django_db

HOW_PAID_SAYS = (
    "This sends money back to the payer's card and puts the credit part back on their credit. "
    "A full refund frees their seat and promotes the waitlist."
)
ALL_CREDIT_SAYS = (
    "This puts the whole amount on their credit; their card gets nothing back. "
    "A full refund frees their seat and promotes the waitlist."
)
CREDIT_ONLY_SAYS = (
    "This puts the money back on their credit; no card was charged. "
    "A full refund frees their seat and promotes the waitlist."
)


def _member() -> Member:
    member: Member = User.objects.create_user(username="tamsin").member
    return member


def _paid(member: Member | None, *, card: int, credit: int, **fields: Any) -> Registration:
    registration: Registration = RegistrationFactory(
        status=Registration.Status.CONFIRMED,
        member=member,
        amount_paid_cents=card + credit,
        credit_cents=credit,
        stripe_payment_id="pi_refund_credit" if card else "",
        confirmed_at=timezone.now(),
        class_offering__title="Wheel Throwing Basics",
        **fields,
    )
    if member is not None:
        Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=credit, member=member, kind=Credit.Kind.REDEEMED)
    Credit.objects.create(
        unit=Credit.Unit.DOLLARS, amount=-credit, member=member, kind=Credit.Kind.SPENT, registration=registration
    )
    return registration


def _form(client: Any, registration: Registration) -> str:
    return client.get(reverse("classes:admin_registration_refund_form", args=[registration.pk])).content.decode()


def describe_the_refund_modal():
    def it_offers_send_it_back_with_the_split_on_a_card_and_credit_payment(admin_user, client):
        client.force_login(admin_user)
        content = _form(client, _paid(_member(), card=4500, credit=4000))

        assert "Paid $85.00" in content
        assert "($45.00 card, $40.00 credit)" in content
        assert "Send it back" in content
        assert "How it was paid" in content
        assert "Card back to the card, credit back to their credit." in content
        assert "All as credit" in content
        assert "The whole amount goes to their credit on My Tab. Nothing goes to the card." in content
        assert "data-refund-split" in content
        assert "To their card" in content
        assert "To their credit" in content
        assert "cardLeft: 4500, creditLeft: 4000" in content
        assert HOW_PAID_SAYS in content
        assert ALL_CREDIT_SAYS in content
        assert "css/credit" in content

    def it_offers_no_choice_on_a_signup_paid_wholly_with_credit(admin_user, client):
        client.force_login(admin_user)
        content = _form(client, _paid(_member(), card=0, credit=3500))

        assert "Paid $35.00" in content
        assert ", all with credit" in content
        assert "Send it back" not in content
        assert "data-refund-split" not in content
        assert CREDIT_ONLY_SAYS in content

    def it_offers_no_choice_on_a_card_payment(admin_user, client):
        registration: Registration = RegistrationFactory(
            status=Registration.Status.CONFIRMED, amount_paid_cents=5000, stripe_payment_id="pi_card_only"
        )
        client.force_login(admin_user)
        content = _form(client, registration)

        assert "Send it back" not in content
        assert "credit" not in content.lower().split("pl-refund-context", 1)[1].split("</div>", 1)[0]
        assert "This sends money back to the payer's card. A full refund" in content

    def it_retries_only_the_card_part_of_a_failed_refund(admin_user, client):
        registration = _paid(_member(), card=4500, credit=4000)
        PaymentRefund.objects.create(
            registration=registration, amount_cents=8500, credit_cents=4000, status=PaymentRefund.Status.FAILED
        )
        client.force_login(admin_user)
        content = _form(client, registration)

        assert "Retry the failed refund of <strong>$45.00</strong>" in content


def describe_refunding_from_the_modal():
    def it_sends_all_of_it_to_credit_when_the_admin_picks_all_as_credit(admin_user, client):
        member = _member()
        registration = _paid(member, card=4500, credit=4000)
        client.force_login(admin_user)

        with patch("billing.stripe_utils.create_refund") as stripe_refund:
            response = client.post(
                reverse("classes:admin_registration_refund", args=[registration.pk]),
                {"amount": "85.00", "reason": "", "send_back": "credit"},
            )

        assert response.status_code == 204
        stripe_refund.assert_not_called()
        refund = registration.refunds.get()
        assert (refund.status, refund.credit_cents) == (PaymentRefund.Status.SUCCEEDED, 8500)
        assert Credit.objects.dollar_balance(member) == 8500

    def it_splits_a_partial_refund_the_way_it_was_paid(admin_user, client):
        registration = _paid(_member(), card=4500, credit=4000)
        client.force_login(admin_user)

        with patch(
            "billing.stripe_utils.create_refund", return_value={"id": "re_split", "status": "succeeded", "amount": 1588}
        ) as stripe_refund:
            response = client.post(
                reverse("classes:admin_registration_refund", args=[registration.pk]),
                {"amount": "30.00", "reason": "", "send_back": "how_paid"},
            )

        assert response.status_code == 204
        assert stripe_refund.call_args.kwargs["amount_cents"] == 1588
        assert registration.refunds.get().credit_cents == 1412

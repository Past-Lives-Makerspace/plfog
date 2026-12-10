"""A signup paid with credit counts as paid wherever money comes back (#1490 part 4b)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from billing.models import Credit, PaymentRefund
from classes.factories import ClassOfferingFactory, ClassSessionFactory, RegistrationFactory
from classes.models import ClassOffering, Registration
from membership.models import Member

pytestmark = pytest.mark.django_db


def _member() -> Member:
    member: Member = User.objects.create_user(username="credit-payer").member
    return member


def _credit_only(member: Member, *, starts_in: timedelta = timedelta(days=3), **fields: Any) -> Registration:
    """A confirmed signup paid $35 wholly with ``member``'s credit, on a class starting ``starts_in`` from now."""
    offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED)
    starts = timezone.now() + starts_in
    ClassSessionFactory(class_offering=offering, starts_at=starts, ends_at=starts + timedelta(hours=2))
    values: dict[str, Any] = {
        "class_offering": offering,
        "member": member,
        "status": Registration.Status.CONFIRMED,
        "amount_paid_cents": 3500,
        "credit_cents": 3500,
        "stripe_payment_id": "",
        **fields,
    }
    registration: Registration = RegistrationFactory(**values)
    Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=3500, member=member, kind=Credit.Kind.REDEEMED)
    Credit.objects.create(
        unit=Credit.Unit.DOLLARS, amount=-3500, member=member, kind=Credit.Kind.SPENT, registration=registration
    )
    return registration


def describe_took_payment():
    def it_is_true_for_a_stripe_payment():
        assert RegistrationFactory(stripe_payment_id="pi_paid").took_payment is True

    def it_is_true_for_credit_spent_on_a_confirmed_signup():
        assert _credit_only(_member()).took_payment is True

    def it_is_false_for_a_pending_checkouts_hold_and_a_free_seat():
        assert RegistrationFactory(status=Registration.Status.PENDING, credit_cents=3500).took_payment is False
        assert RegistrationFactory(stripe_payment_id="").took_payment is False


def describe_a_registrants_own_cancel():
    def it_puts_credit_back_48_hours_or_more_ahead(django_capture_on_commit_callbacks):
        member = _member()
        registration = _credit_only(member)
        assert registration.self_cancel_refund_cents == 3500

        with (
            patch("billing.stripe_utils.create_refund") as stripe_refund,
            django_capture_on_commit_callbacks(execute=True),
        ):
            assert registration.cancel_by_registrant(actor=None) == 3500

        stripe_refund.assert_not_called()
        refund = registration.refunds.get()
        assert (refund.status, refund.credit_cents) == (PaymentRefund.Status.SUCCEEDED, 3500)
        assert Credit.objects.dollar_balance(member) == 3500
        registration.refresh_from_db()
        assert registration.status == Registration.Status.REFUNDED

    def it_refunds_nothing_inside_48_hours():
        registration = _credit_only(_member(), starts_in=timedelta(hours=30))
        assert registration.self_cancel_refund_cents == 0

    def it_gives_back_the_credit_and_leaves_cash_paid_by_hand_alone(django_capture_on_commit_callbacks):
        member = _member()
        offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED)
        starts = timezone.now() + timedelta(days=5)
        ClassSessionFactory(class_offering=offering, starts_at=starts, ends_at=starts + timedelta(hours=2))
        Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=1500, member=member, kind=Credit.Kind.REDEEMED)
        registration = RegistrationFactory(
            class_offering=offering,
            member=member,
            status=Registration.Status.PENDING,
            amount_paid_cents=3500,
            credit_cents=1500,
            stripe_payment_id="",
        )
        Credit.objects.create(
            unit=Credit.Unit.DOLLARS, amount=-1500, member=member, kind=Credit.Kind.SPENT, registration=registration
        )
        with patch("billing.stripe_utils.expire_checkout_session"):
            registration.confirm_pending_payment(actor=None)
        registration.refresh_from_db()
        registration.mark_paid(actor=None)  # the other $20.00 in cash
        registration.refresh_from_db()
        assert (registration.amount_paid_cents, registration.hand_paid_cents) == (3500, 2000)
        assert registration.self_cancel_refund_cents == 1500

        with (
            patch("billing.stripe_utils.create_refund") as stripe_refund,
            django_capture_on_commit_callbacks(execute=True),
        ):
            assert registration.cancel_by_registrant(actor=None) == 1500

        stripe_refund.assert_not_called()
        refund = registration.refunds.get()
        assert (refund.amount_cents, refund.credit_cents, refund.status) == (1500, 1500, PaymentRefund.Status.SUCCEEDED)
        assert Credit.objects.dollar_balance(member) == 1500
        registration.refresh_from_db()
        assert (registration.status, registration.refundable_cents) == (Registration.Status.CANCELLED, 2000)


def describe_a_payment_link_after_a_staff_confirm():
    def it_keeps_the_credit_in_what_was_paid_and_refunds_both_parts_in_full():
        from classes.webhook_handlers import _handle_class_payment_link

        member = _member()
        Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=1500, member=member, kind=Credit.Kind.REDEEMED)
        registration = RegistrationFactory(
            member=member,
            status=Registration.Status.PENDING,
            amount_paid_cents=3500,
            credit_cents=1500,
            stripe_payment_id="",
        )
        Credit.objects.create(
            unit=Credit.Unit.DOLLARS, amount=-1500, member=member, kind=Credit.Kind.SPENT, registration=registration
        )
        with patch("billing.stripe_utils.expire_checkout_session"):
            registration.confirm_pending_payment(actor=None)
        _handle_class_payment_link(
            {
                "id": "cs_link",
                "payment_intent": "pi_link",
                "payment_status": "paid",
                "amount_total": 2000,
                "metadata": {"kind": "class_payment_link", "registration_id": str(registration.pk)},
            }
        )
        registration.refresh_from_db()
        assert (registration.amount_paid_cents, registration.balance_due_cents) == (3500, 0)

        with patch(
            "billing.stripe_utils.create_refund", return_value={"id": "re_link", "status": "succeeded", "amount": 2000}
        ) as stripe_refund:
            refund = registration.issue_refund()

        assert stripe_refund.call_args.kwargs["amount_cents"] == 2000
        assert (refund.amount_cents, refund.credit_cents) == (3500, 1500)
        assert Credit.objects.dollar_balance(member) == 1500

    def it_adds_to_a_card_payment_whose_credit_was_retaken_short():
        from classes.webhook_handlers import _handle_class_payment_link

        # $35: the card paid $20, $15 of credit was planned and only $5 retaken, so $10 stayed due.
        registration = RegistrationFactory(
            status=Registration.Status.CONFIRMED,
            amount_paid_cents=2500,
            credit_cents=500,
            payment_due_cents=3500,
            stripe_payment_id="pi_first",
        )
        _handle_class_payment_link(
            {
                "id": "cs_rest",
                "payment_intent": "pi_rest",
                "payment_status": "paid",
                "amount_total": 1000,
                "metadata": {"kind": "class_payment_link", "registration_id": str(registration.pk)},
            }
        )
        registration.refresh_from_db()
        assert (registration.amount_paid_cents, registration.balance_due_cents) == (3500, 0)


def describe_restore():
    def it_keeps_a_credit_payment_standing():
        registration = _credit_only(_member(), status=Registration.Status.CANCELLED)
        assert registration.restore_price_cents == 0

        restored = registration.restore(actor=None)

        assert restored.pk == registration.pk
        registration.refresh_from_db()
        assert (registration.status, registration.amount_paid_cents, registration.credit_cents) == (
            Registration.Status.CONFIRMED,
            3500,
            3500,
        )

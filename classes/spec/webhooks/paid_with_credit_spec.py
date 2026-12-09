"""A class checkout paid partly with credit (#1490 part 4a): the webhook, a released hold and the staff confirm."""

from __future__ import annotations

from typing import Any

import pytest
from django.contrib.auth.models import User

from billing.credit_spend import hold_for_registration
from billing.models import Credit
from classes.factories import ClassOfferingFactory, RegistrationFactory
from classes.models import EXPIRED_HOLD_CANCEL_REASON, ClassOffering, Registration
from classes.webhook_handlers import apply_paid_class_session
from membership.models import Member

pytestmark = pytest.mark.django_db


def _member() -> Member:
    member: Member = User.objects.create_user(username="payer").member
    Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=4000, member=member, kind=Credit.Kind.REDEEMED)
    return member


@pytest.fixture
def member() -> Member:
    return _member()


@pytest.fixture
def held(member: Member) -> Registration:
    offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED, price_cents=10000)
    registration: Registration = RegistrationFactory(
        class_offering=offering,
        status=Registration.Status.PENDING,
        amount_paid_cents=10000,
        stripe_session_id="cs_credit",
        email="payer@example.com",
    )
    hold_for_registration(registration, member, price_cents=10000, shown_cents=4000)
    return registration


def _session(member: Member, **metadata: str) -> dict[str, Any]:
    return {
        "id": "cs_credit",
        "payment_status": "paid",
        "payment_intent": "pi_credit",
        "amount_total": 6000,
        "metadata": {"kind": "class_registration", **metadata},
    }


def _credit_metadata(member: Member) -> dict[str, str]:
    return {"credit_cents": "4000", "credit_member_id": str(member.pk)}


def describe_the_payment_webhook():
    def it_records_the_whole_price_as_paid_with_the_credit_part_beside_it(held, member):
        assert apply_paid_class_session(held.pk, _session(member, **_credit_metadata(member))) == "confirmed"

        held.refresh_from_db()
        assert held.status == Registration.Status.CONFIRMED
        assert (held.amount_paid_cents, held.credit_cents, held.balance_due_cents) == (10000, 4000, 0)
        assert Credit.objects.dollar_balance(member) == 0

    def it_takes_the_credit_again_when_the_hold_was_released_before_the_payment_landed(held, member):
        held.release_hold(reason=EXPIRED_HOLD_CANCEL_REASON)
        assert Credit.objects.dollar_balance(member) == 4000

        apply_paid_class_session(held.pk, _session(member, **_credit_metadata(member)))

        held.refresh_from_db()
        assert held.status == Registration.Status.CONFIRMED
        assert (held.amount_paid_cents, held.credit_cents, held.payment_due_cents) == (10000, 4000, 0)
        assert Credit.objects.dollar_balance(member) == 0

    def it_leaves_what_the_balance_no_longer_holds_owed(held, member):
        held.release_hold(reason=EXPIRED_HOLD_CANCEL_REASON)
        Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=-2500, member=member, kind=Credit.Kind.SPENT)

        apply_paid_class_session(held.pk, _session(member, **_credit_metadata(member)))

        held.refresh_from_db()
        assert (held.amount_paid_cents, held.credit_cents) == (7500, 1500)
        assert held.balance_due_cents == 2500
        assert held.is_unpaid

    def it_takes_nothing_for_a_session_that_spent_no_credit(held, member):
        held.release_hold(reason=EXPIRED_HOLD_CANCEL_REASON)

        apply_paid_class_session(held.pk, _session(member))

        held.refresh_from_db()
        assert (held.amount_paid_cents, held.credit_cents) == (6000, 0)
        assert Credit.objects.dollar_balance(member) == 4000


def describe_a_superseded_session_paid():
    def it_gives_back_a_hold_the_paid_session_did_not_plan(held, member):
        # Session A charged the whole price to the card; a resume then held $40 for session B,
        # A's expiry failed, and A is the one paid.
        session = {**_session(member, credit_cents="0"), "amount_total": 10000}

        apply_paid_class_session(held.pk, session)

        held.refresh_from_db()
        assert (held.amount_paid_cents, held.credit_cents) == (10000, 0)
        assert Credit.objects.dollar_balance(member) == 4000

    def it_takes_the_credit_the_paid_session_planned_beyond_the_hold(member):
        offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED, price_cents=10000)
        registration: Registration = RegistrationFactory(
            class_offering=offering, status=Registration.Status.PENDING, stripe_session_id="cs_credit"
        )
        hold_for_registration(registration, member, price_cents=10000, shown_cents=4000)
        Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=1000, member=member, kind=Credit.Kind.REDEEMED)
        session = {**_session(member, credit_cents="5000", credit_member_id=str(member.pk)), "amount_total": 5000}

        apply_paid_class_session(registration.pk, session)

        registration.refresh_from_db()
        assert (registration.amount_paid_cents, registration.credit_cents) == (10000, 5000)
        assert Credit.objects.dollar_balance(member) == 0


def describe_ending_an_unfinished_checkout():
    def it_gives_the_held_credit_back_when_the_checkout_is_abandoned(held, member):
        assert held.release_hold(reason=EXPIRED_HOLD_CANCEL_REASON)

        held.refresh_from_db()
        assert (held.status, held.credit_cents) == (Registration.Status.CANCELLED, 0)
        assert Credit.objects.dollar_balance(member) == 4000

    def it_gives_the_held_credit_back_when_a_pending_signup_is_marked_refunded(held, member):
        held.mark_refunded(reason="never paid")

        held.refresh_from_db()
        assert (held.status, held.credit_cents) == (Registration.Status.REFUNDED, 0)
        assert Credit.objects.dollar_balance(member) == 4000

    def it_keeps_the_credit_a_confirmed_seat_paid_with_when_it_is_cancelled(held, member):
        apply_paid_class_session(held.pk, _session(member, **_credit_metadata(member)))
        held.refresh_from_db()

        held.cancel(reason="staff")

        held.refresh_from_db()
        assert held.credit_cents == 4000
        assert Credit.objects.dollar_balance(member) == 0

    def it_keeps_the_credit_as_paid_when_staff_confirm_by_hand(held, member):
        held.confirm_pending_payment(actor=None)

        held.refresh_from_db()
        assert held.status == Registration.Status.CONFIRMED
        assert (held.amount_paid_cents, held.payment_due_cents, held.balance_due_cents) == (4000, 10000, 6000)
        assert Credit.objects.dollar_balance(member) == 0

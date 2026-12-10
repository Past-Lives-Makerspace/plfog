"""Refunds send credit back where it came from (#1490 part 4b): the split, the give back and the engine."""

from __future__ import annotations

import threading
import time
from itertools import count
from typing import Any
from unittest.mock import patch

import pytest
import stripe
from django.contrib.auth.models import User
from django.db import connection
from django.utils import timezone

from billing import credit_spend
from billing.credit_spend import give_back, plan_refund, refund_home
from billing.exceptions import AlreadyRefundedError, RefundError, RefundNotPossibleError
from billing.models import Credit, GiftCertificate, PaymentRefund
from billing.refunds import issue_refund, retry_refund
from classes.factories import RegistrationFactory
from classes.models import Registration
from membership.models import Member
from tests.membership.factories import MembershipPlanFactory

pytestmark = pytest.mark.django_db

_serial = count(1)


def _stripe_ok(**kwargs: Any) -> dict[str, Any]:
    return {"id": f"re_credit_{next(_serial)}", "status": "succeeded", "amount": kwargs["amount_cents"]}


@pytest.fixture
def mock_create() -> Any:
    """Stripe's refund call, answering each refund succeeded."""
    with patch("billing.stripe_utils.create_refund", side_effect=_stripe_ok) as mocked:
        yield mocked


def _member(username: str = "payer") -> Member:
    member: Member = User.objects.create_user(username=username).member
    return member


def _code(code: str = "PL-7KQ4-M2XD") -> GiftCertificate:
    return GiftCertificate.objects.create(
        amount_cents=5000,
        recipient_name="Sam Okafor",
        recipient_email="sam@example.com",
        from_name="Jordan",
        buyer_name="Jordan Lee",
        buyer_email="jordan@example.com",
        code=code,
        issued_at=timezone.now(),
    )


def _paid(
    *, card: int = 4500, credit: int = 4000, member: Member | None = None, code: GiftCertificate | None = None
) -> Registration:
    """A confirmed signup paid ``card`` by card and ``credit`` with the member's or the code's credit."""
    registration: Registration = RegistrationFactory(
        status=Registration.Status.CONFIRMED,
        member=member,
        amount_paid_cents=card + credit,
        credit_cents=credit,
        stripe_payment_id=f"pi_credit_{next(_serial)}" if card else "",
        confirmed_at=timezone.now(),
    )
    if credit and member is not None:
        Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=credit, member=member, kind=Credit.Kind.REDEEMED)
    if credit:
        Credit.objects.create(
            unit=Credit.Unit.DOLLARS,
            amount=-credit,
            member=member,
            certificate=code if member is None else None,
            kind=Credit.Kind.SPENT,
            registration=registration,
        )
    return registration


def _returned(registration: Registration, kind: str) -> list[tuple[int, int | None, int | None]]:
    lines = Credit.objects.filter(registration=registration, kind=kind).order_by("pk")
    return [(line.amount, line.member_id, line.certificate_id) for line in lines]


def describe_plan_refund():
    def it_splits_a_partial_refund_in_the_proportion_it_was_paid():
        split = plan_refund(3000, card_left=4500, credit_left=4000, all_as_credit=False)
        assert (split.card_cents, split.credit_cents) == (1588, 1412)

    def it_rounds_half_up_and_the_parts_always_sum_to_the_amount():
        for amount in range(1, 8501, 7):
            split = plan_refund(amount, card_left=4500, credit_left=4000, all_as_credit=False)
            assert split.card_cents + split.credit_cents == amount
            assert 0 <= split.card_cents <= 4500
            assert 0 <= split.credit_cents <= 4000
            assert not 0 < split.card_cents < 50
        assert plan_refund(2, card_left=100, credit_left=100, all_as_credit=False).card_cents == 0

    def it_sends_the_whole_remainder_back_each_way():
        split = plan_refund(8500, card_left=4500, credit_left=4000, all_as_credit=False)
        assert (split.card_cents, split.credit_cents) == (4500, 4000)

    def it_puts_everything_on_credit_when_asked():
        split = plan_refund(8500, card_left=4500, credit_left=4000, all_as_credit=True)
        assert (split.card_cents, split.credit_cents) == (0, 8500)

    def it_raises_a_card_part_under_fifty_cents_to_fifty_when_the_card_has_it():
        split = plan_refund(100, card_left=4500, credit_left=8000, all_as_credit=False)
        assert (split.card_cents, split.credit_cents) == (50, 50)

    def it_moves_a_card_part_under_fifty_cents_to_credit_when_the_card_has_less():
        split = plan_refund(3000, card_left=30, credit_left=4000, all_as_credit=False)
        assert (split.card_cents, split.credit_cents) == (0, 3000)

    def it_keeps_a_small_card_part_the_credit_cannot_take():
        split = plan_refund(40, card_left=30, credit_left=10, all_as_credit=False)
        assert (split.card_cents, split.credit_cents) == (30, 10)

    def it_is_a_plain_card_refund_with_no_credit_left():
        split = plan_refund(30, card_left=4500, credit_left=0, all_as_credit=False)
        assert (split.card_cents, split.credit_cents) == (30, 0)


def describe_refund_home():
    def it_is_the_member_who_spent_the_credit():
        member = _member()
        assert refund_home(_paid(member=member)) == (member.pk, None)

    def it_is_the_signups_member_when_no_credit_was_spent():
        member = _member()
        assert refund_home(_paid(credit=0, member=member)) == (member.pk, None)

    def it_is_the_code_a_guest_spent():
        code = _code()
        assert refund_home(_paid(code=code)) == (None, code.pk)

    def it_is_nobody_for_a_guest_who_paid_by_card():
        assert refund_home(_paid(credit=0)) is None


def describe_give_back():
    def it_restores_spent_credit_and_puts_the_rest_on_the_member_as_refunded():
        member = _member()
        registration = _paid(member=member)

        give_back(registration, 3000)
        give_back(registration, 2000)

        assert _returned(registration, Credit.Kind.RESTORED) == [(3000, member.pk, None), (1000, member.pk, None)]
        assert _returned(registration, Credit.Kind.REFUNDED) == [(1000, member.pk, None)]
        assert Credit.objects.dollar_balance(member) == 5000

    def it_skips_an_owner_whose_credit_is_already_back():
        member = _member()
        registration = _paid(member=member)

        give_back(registration, 4000)
        give_back(registration, 500)

        assert _returned(registration, Credit.Kind.RESTORED) == [(4000, member.pk, None)]
        assert _returned(registration, Credit.Kind.REFUNDED) == [(500, member.pk, None)]

    def it_returns_a_guests_credit_to_the_code_it_came_from():
        code = _code()
        registration = _paid(code=code)

        give_back(registration, 8500)

        assert _returned(registration, Credit.Kind.RESTORED) == [(4000, None, code.pk)]
        assert _returned(registration, Credit.Kind.REFUNDED) == [(4500, None, code.pk)]

    def it_refuses_credit_beyond_the_spend_with_nobody_to_hold_it():
        with pytest.raises(RefundNotPossibleError):
            give_back(_paid(credit=0), 100)


def describe_issuing_a_refund():
    def it_refunds_the_card_part_and_puts_the_credit_part_back(mock_create):
        member = _member()
        registration = _paid(member=member)

        refund = issue_refund(registration, reason="class moved")

        assert mock_create.call_args.kwargs["amount_cents"] == 4500
        assert (refund.status, refund.amount_cents, refund.credit_cents, refund.card_cents) == (
            PaymentRefund.Status.SUCCEEDED,
            8500,
            4000,
            4500,
        )
        assert _returned(registration, Credit.Kind.RESTORED) == [(4000, member.pk, None)]
        registration.refresh_from_db()
        assert registration.status == Registration.Status.REFUNDED

    def it_splits_a_partial_refund_the_way_it_was_paid(mock_create):
        registration = _paid(member=_member())

        refund = issue_refund(registration, amount_cents=3000)

        assert mock_create.call_args.kwargs["amount_cents"] == 1588
        assert refund.credit_cents == 1412
        registration.refresh_from_db()
        assert (registration.status, registration.refundable_cents) == (Registration.Status.CONFIRMED, 5500)
        assert (registration.card_left_cents, registration.credit_left_cents) == (2912, 2588)

    def it_sends_all_of_it_to_credit_without_calling_stripe(mock_create):
        member = _member()
        registration = _paid(member=member)

        refund = issue_refund(registration, all_as_credit=True)

        mock_create.assert_not_called()
        assert (refund.status, refund.credit_cents, refund.stripe_refund_id) == (
            PaymentRefund.Status.SUCCEEDED,
            8500,
            "",
        )
        assert Credit.objects.dollar_balance(member) == 8500
        assert _returned(registration, Credit.Kind.REFUNDED) == [(4500, member.pk, None)]

    def it_never_asks_stripe_for_more_than_it_charged(mock_create):
        # The webhook took back $25 of a planned $40; staff took the $15 shortfall in cash.
        registration = _paid(card=6000, credit=2500, member=_member())
        Registration.objects.filter(pk=registration.pk).update(hand_paid_cents=1500)
        registration.refresh_from_db()

        refund = issue_refund(registration)

        assert mock_create.call_args.kwargs["amount_cents"] == 4500
        assert (refund.status, refund.amount_cents, refund.credit_cents) == (PaymentRefund.Status.SUCCEEDED, 7000, 2500)
        registration.refresh_from_db()
        assert (registration.refundable_cents, registration.refundable_here_cents) == (1500, 0)
        assert registration.status == Registration.Status.CONFIRMED

    def it_refunds_a_signup_paid_wholly_with_credit(mock_create):
        member = _member()
        registration = _paid(card=0, credit=3500, member=member)
        assert registration.took_payment is True

        refund = issue_refund(registration)

        mock_create.assert_not_called()
        assert refund.status == PaymentRefund.Status.SUCCEEDED
        assert Credit.objects.dollar_balance(member) == 3500
        with pytest.raises(AlreadyRefundedError):
            issue_refund(registration)

    def it_refuses_all_as_credit_with_nobody_to_hold_it(mock_create):
        with pytest.raises(RefundNotPossibleError):
            issue_refund(_paid(credit=0), all_as_credit=True)
        assert not PaymentRefund.objects.exists()

    def it_refunds_only_the_credit_when_the_rest_was_paid_by_hand(mock_create):
        member = _member()
        registration = _paid(card=0, credit=3500, member=member)
        Registration.objects.filter(pk=registration.pk).update(amount_paid_cents=5000, hand_paid_cents=1500)

        refund = issue_refund(Registration.objects.get(pk=registration.pk))

        mock_create.assert_not_called()
        assert (refund.amount_cents, refund.credit_cents) == (3500, 3500)
        assert Credit.objects.dollar_balance(member) == 3500
        with pytest.raises(AlreadyRefundedError):
            issue_refund(Registration.objects.get(pk=registration.pk))

    def it_never_refunds_a_pending_checkouts_hold(mock_create):
        registration = _paid(member=_member())
        Registration.objects.filter(pk=registration.pk).update(status=Registration.Status.PENDING, stripe_payment_id="")
        registration.refresh_from_db()

        assert registration.took_payment is False
        with pytest.raises(RefundNotPossibleError):
            issue_refund(registration)

    def it_keeps_the_credit_back_when_the_card_fails_and_retries_only_the_card():
        member = _member()
        registration = _paid(member=member)
        with patch("billing.stripe_utils.create_refund", side_effect=stripe.InvalidRequestError("declined", None)):
            with pytest.raises(RefundError):
                issue_refund(registration)
        refund = registration.refunds.get()
        assert refund.status == PaymentRefund.Status.FAILED
        assert Credit.objects.dollar_balance(member) == 4000
        registration.refresh_from_db()
        assert (registration.refundable_cents, registration.credit_left_cents) == (4500, 0)

        with patch("billing.stripe_utils.create_refund", side_effect=_stripe_ok) as retried:
            retry_refund(refund)

        assert retried.call_args.kwargs["amount_cents"] == 4500
        assert Credit.objects.dollar_balance(member) == 4000
        registration.refresh_from_db()
        assert registration.status == Registration.Status.REFUNDED


def describe_the_ledger_words():
    def it_says_where_returned_credit_came_from(mock_create):
        member = _member()
        registration = _paid(member=member)
        registration.class_offering.title = "Wheel Throwing Basics"
        registration.class_offering.save(update_fields=["title"])
        issue_refund(registration, all_as_credit=True)

        words = {line.kind: line.words.text for line in Credit.objects.recent_for(member)}

        assert words[Credit.Kind.RESTORED] == "Back from Wheel Throwing Basics"
        assert words[Credit.Kind.REFUNDED] == "Refunded from Wheel Throwing Basics as credit"


def describe_two_refunds_of_one_signup():
    @pytest.mark.postgres_only
    @pytest.mark.django_db(transaction=True)
    def it_returns_the_credit_once():
        MembershipPlanFactory()  # a transactional spec runs after a flush, which took the migrations' seeded plan
        member = _member("racer")
        registration = _paid(card=0, credit=4000, member=member)
        start = threading.Barrier(2)
        outcomes: list[str] = []
        real_give_back = credit_spend.give_back

        def slow_give_back(*args: Any, **kwargs: Any) -> None:
            # Inside the refund's row lock: without it both would have read $40 left to refund.
            real_give_back(*args, **kwargs)
            time.sleep(0.3)

        def refund() -> None:
            try:
                start.wait()
                issue_refund(Registration.objects.get(pk=registration.pk))
                outcomes.append("refunded")
            except AlreadyRefundedError:
                outcomes.append("already")
            finally:
                connection.close()

        with patch.object(credit_spend, "give_back", slow_give_back):
            threads = [threading.Thread(target=refund) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        assert sorted(outcomes) == ["already", "refunded"]
        assert Credit.objects.dollar_balance(member) == 4000
        assert Credit.objects.filter(kind=Credit.Kind.RESTORED).count() == 1

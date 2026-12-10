"""A gift code spent at class checkout (#1490 part 4c): the code pays first, from its own balance, under its row lock."""

from __future__ import annotations

import threading
import time
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.utils import timezone

from billing import credit_spend
from billing.credit_spend import (
    give_back,
    hold_for_registration,
    plan_spend,
    release_registration_hold,
    retake_for_paid_registration,
    settle_paid_hold,
)
from billing.exceptions import CreditChangedError
from billing.models import Credit, GiftCertificate, PaymentRefund
from billing.refunds import issue_refund
from classes.factories import RegistrationFactory
from classes.models import Registration
from membership.models import Member
from tests.membership.factories import MembershipPlanFactory

pytestmark = pytest.mark.django_db


def _member(username: str = "spender") -> Member:
    member: Member = User.objects.create_user(username=username).member
    return member


def _give(member: Member, cents: int) -> None:
    Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=cents, member=member, kind=Credit.Kind.REDEEMED)


def _code(cents: int = 5000, code: str = "PL-7KQ4-M2XD") -> GiftCertificate:
    certificate = GiftCertificate.objects.create(
        amount_cents=cents,
        recipient_name="Sam Okafor",
        recipient_email="sam@example.com",
        from_name="Jordan",
        buyer_name="Jordan Lee",
        buyer_email="jordan@example.com",
        code=code,
        issued_at=timezone.now(),
    )
    Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=cents, certificate=certificate, kind=Credit.Kind.BOUGHT)
    return certificate


def _pending(**fields: Any) -> Registration:
    registration: Registration = RegistrationFactory(status=Registration.Status.PENDING, **fields)
    return registration


def describe_plan_spend_with_a_code():
    def it_spends_the_code_first_then_the_members_credit_then_the_card():
        spend = plan_spend(8500, 4000, 5000)
        assert (spend.code_cents, spend.member_cents, spend.card_cents) == (5000, 3500, 0)
        assert (spend.code_left_cents, spend.left_cents, spend.covers) == (0, 500, True)

    def it_leaves_the_rest_on_the_code_when_the_code_covers_the_price():
        spend = plan_spend(8500, 4000, 10000)
        assert (spend.code_cents, spend.member_cents, spend.code_left_cents) == (8500, 0, 1500)

    def it_takes_the_fifty_cent_floor_off_the_members_part_before_the_codes():
        spend = plan_spend(8500, 3480, 5000)
        assert (spend.code_cents, spend.member_cents, spend.card_cents) == (5000, 3450, 50)

    def it_takes_the_floor_off_the_code_when_there_is_no_member_part():
        spend = plan_spend(8500, 0, 8480)
        assert (spend.code_cents, spend.card_cents) == (8450, 50)


def describe_holding_a_code():
    def it_writes_a_spent_line_owned_by_the_code_and_one_by_the_member():
        member, certificate = _member(), _code(5000)
        _give(member, 4000)
        registration = _pending()

        spend = hold_for_registration(
            registration, member, price_cents=8500, shown_cents=3500, certificate=certificate, code_shown_cents=5000
        )

        assert spend.card_cents == 0 and registration.credit_cents == 8500
        held = sorted(Credit.objects.held_by(registration).values_list("amount", "member_id", "certificate_id"))
        assert held == [(-5000, None, certificate.pk), (-3500, member.pk, None)]
        assert Credit.objects.code_balance(certificate) == 0
        assert Credit.objects.dollar_balance(member) == 500

    def it_holds_a_guests_code_with_no_member():
        certificate = _code(10000)
        registration = _pending()

        hold_for_registration(
            registration, None, price_cents=8500, shown_cents=0, certificate=certificate, code_shown_cents=8500
        )

        assert Credit.objects.code_balance(certificate) == 1500

    def it_refuses_and_moves_nothing_when_the_code_was_spent_since_the_page_was_drawn():
        certificate = _code(5000)
        Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=-5000, certificate=certificate, kind=Credit.Kind.SPENT)
        registration = _pending()

        with pytest.raises(CreditChangedError):
            hold_for_registration(
                registration, None, price_cents=8500, shown_cents=0, certificate=certificate, code_shown_cents=5000
            )

        assert not Credit.objects.held_by(registration).exists()

    def it_gives_the_code_back_on_a_re_mint_that_drops_it_and_when_the_hold_ends():
        certificate = _code(5000)
        registration = _pending()
        hold_for_registration(
            registration, None, price_cents=8500, shown_cents=0, certificate=certificate, code_shown_cents=5000
        )

        hold_for_registration(registration, None, price_cents=8500, shown_cents=0)
        assert Credit.objects.code_balance(certificate) == 5000

        hold_for_registration(
            registration, None, price_cents=8500, shown_cents=0, certificate=certificate, code_shown_cents=5000
        )
        assert release_registration_hold(registration) == 5000
        assert Credit.objects.code_balance(certificate) == 5000


def describe_settling_a_paid_code_checkout():
    def it_keeps_a_hold_that_matches_the_paid_session():
        certificate = _code(5000)
        registration = _pending()
        hold_for_registration(
            registration, None, price_cents=8500, shown_cents=0, certificate=certificate, code_shown_cents=5000
        )

        owed = settle_paid_hold(
            registration, planned_cents=0, member_id=0, code_cents=5000, certificate_id=certificate.pk
        )

        assert owed == 0 and Credit.objects.code_balance(certificate) == 0

    def it_moves_a_hold_on_another_code_back_to_the_code_the_paid_session_planned():
        # A resume re-held the same cents on code Y; the older session, planned on code X, is the one paid.
        planned, other = _code(5000), _code(5000, code="PL-9RTW-4HJN")
        registration = _pending()
        hold_for_registration(
            registration, None, price_cents=8500, shown_cents=0, certificate=other, code_shown_cents=5000
        )

        owed = settle_paid_hold(registration, planned_cents=0, member_id=0, code_cents=5000, certificate_id=planned.pk)

        assert owed == 0 and registration.credit_cents == 5000
        assert Credit.objects.code_balance(planned) == 0
        assert Credit.objects.code_balance(other) == 5000

    def it_takes_the_code_again_then_the_member_when_the_hold_was_released():
        member, certificate = _member(), _code(5000)
        _give(member, 1000)
        registration = _pending()

        owed = settle_paid_hold(
            registration, planned_cents=2000, member_id=member.pk, code_cents=5000, certificate_id=certificate.pk
        )

        assert owed == 1000
        assert registration.credit_cents == 6000
        assert Credit.objects.code_balance(certificate) == 0 and Credit.objects.dollar_balance(member) == 0

    def it_retakes_only_what_the_code_still_holds():
        certificate = _code(3000)
        registration = _pending()

        assert retake_for_paid_registration(registration, certificate_id=certificate.pk, cents=5000) == 3000
        assert registration.credit_cents == 3000


def describe_refunding_a_code_paid_part():
    def it_gives_a_guests_code_part_back_to_the_code():
        certificate = _code(5000)
        registration = _pending()
        hold_for_registration(
            registration, None, price_cents=8500, shown_cents=0, certificate=certificate, code_shown_cents=5000
        )

        give_back(registration, 5000)

        assert Credit.objects.code_balance(certificate) == 5000

    def it_returns_a_members_code_part_to_the_code_and_their_own_part_to_them():
        member, certificate = _member(), _code(5000)
        _give(member, 4000)
        registration = _pending(member=member)
        hold_for_registration(
            registration, member, price_cents=8500, shown_cents=3500, certificate=certificate, code_shown_cents=5000
        )

        give_back(registration, 8500)

        assert Credit.objects.code_balance(certificate) == 5000
        assert Credit.objects.dollar_balance(member) == 4000

    @patch("billing.stripe_utils.create_refund")
    def it_refunds_a_signup_the_code_paid_for_with_no_card(mock_refund):
        certificate = _code(10000)
        registration = _pending()
        hold_for_registration(
            registration, None, price_cents=8500, shown_cents=0, certificate=certificate, code_shown_cents=8500
        )
        Registration.objects.filter(pk=registration.pk).update(
            status=Registration.Status.CONFIRMED, amount_paid_cents=8500, confirmed_at=timezone.now()
        )
        registration.refresh_from_db()

        refund = issue_refund(registration)

        mock_refund.assert_not_called()
        assert refund.status == PaymentRefund.Status.SUCCEEDED and refund.credit_cents == 8500
        assert Credit.objects.code_balance(certificate) == 10000


def describe_two_checkouts_on_one_code():
    @pytest.mark.postgres_only
    @pytest.mark.django_db(transaction=True)
    def it_lets_one_spend_it_and_tells_the_other_it_changed():
        MembershipPlanFactory()  # a transactional spec runs after a flush, which took the migrations' seeded plan
        certificate = _code(5000)
        registrations = [_pending(), _pending()]
        start = threading.Barrier(len(registrations))
        outcomes: list[str] = []
        real_plan = credit_spend.plan_spend

        def slow_plan(*args: Any, **kwargs: Any) -> credit_spend.CreditSpend:
            # Inside the lock, after the code's balance was read: without the lock both would read $50 here.
            spend = real_plan(*args, **kwargs)
            time.sleep(0.3)
            return spend

        def checkout(registration: Registration) -> None:
            try:
                start.wait()
                hold_for_registration(
                    registration, None, price_cents=8500, shown_cents=0, certificate=certificate, code_shown_cents=5000
                )
                outcomes.append("held")
            except CreditChangedError as refusal:
                outcomes.append(str(refusal))
            finally:
                connection.close()

        with patch.object(credit_spend, "plan_spend", slow_plan):
            threads = [threading.Thread(target=checkout, args=(registration,)) for registration in registrations]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        assert sorted(outcomes) == ["Your credit just changed. Check the total and try again.", "held"]
        assert Credit.objects.code_balance(certificate) == 0
        assert Credit.objects.filter(kind=Credit.Kind.SPENT).count() == 1

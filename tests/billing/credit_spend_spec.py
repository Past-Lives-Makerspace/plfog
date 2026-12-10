"""Dollar credit spent at class checkout (#1490 part 4): the plan, the hold, its release and the retake."""

from __future__ import annotations

import threading
import time
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.db import connection

from billing import credit_spend
from billing.credit_spend import (
    STRIPE_MIN_CHARGE_CENTS,
    hold_for_registration,
    plan_spend,
    release_registration_hold,
    retake_for_paid_registration,
)
from billing.exceptions import CreditChangedError
from billing.models import Credit
from classes.factories import RegistrationFactory
from classes.models import Registration
from membership.models import Member
from tests.membership.factories import MembershipPlanFactory

pytestmark = pytest.mark.django_db


def _member(username: str = "spender") -> Member:
    member: Member = User.objects.create_user(username=username).member
    return member


def _give(member: Member, cents: int) -> Credit:
    return Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=cents, member=member, kind=Credit.Kind.REDEEMED)


def _pending(**fields: Any) -> Registration:
    registration: Registration = RegistrationFactory(status=Registration.Status.PENDING, **fields)
    return registration


def describe_plan_spend():
    def it_takes_credit_first_and_leaves_the_rest_to_the_card():
        spend = plan_spend(8500, 4000)
        assert (spend.credit_cents, spend.card_cents, spend.left_cents, spend.covers) == (4000, 4500, 0, False)

    def it_covers_the_whole_price_when_the_balance_allows():
        spend = plan_spend(3500, 4000)
        assert (spend.credit_cents, spend.card_cents, spend.left_cents, spend.covers) == (3500, 0, 500, True)

    def it_uses_less_credit_so_the_card_never_pays_under_fifty_cents():
        spend = plan_spend(8500, 8480)
        assert spend.card_cents == STRIPE_MIN_CHARGE_CENTS
        assert (spend.credit_cents, spend.left_cents) == (8450, 30)

    def it_spends_nothing_with_no_balance():
        spend = plan_spend(8500, 0)
        assert (spend.credit_cents, spend.card_cents, spend.covers) == (0, 8500, False)

    def it_spends_nothing_on_a_free_seat():
        spend = plan_spend(0, 4000)
        assert (spend.credit_cents, spend.card_cents, spend.covers) == (0, 0, False)


def describe_hold_for_registration():
    def it_writes_one_spent_line_against_the_signup_and_records_the_credit_part():
        member = _member()
        _give(member, 4000)
        registration = _pending()

        spend = hold_for_registration(registration, member, price_cents=8500, shown_cents=4000)

        assert spend.card_cents == 4500
        line = Credit.objects.held_by(registration).get()
        assert (line.amount, line.member, line.kind) == (-4000, member, Credit.Kind.SPENT)
        registration.refresh_from_db()
        assert registration.credit_cents == 4000
        assert Credit.objects.dollar_balance(member) == 0

    def it_replaces_an_earlier_hold_instead_of_spending_twice():
        member = _member()
        _give(member, 4000)
        registration = _pending()
        hold_for_registration(registration, member, price_cents=8500, shown_cents=4000)

        spend = hold_for_registration(registration, member, price_cents=3000, shown_cents=3000)

        assert spend.covers
        assert list(Credit.objects.held_by(registration).values_list("amount", flat=True)) == [-3000]
        assert Credit.objects.dollar_balance(member) == 1000

    def it_gives_back_the_hold_when_the_signup_stops_using_credit():
        member = _member()
        _give(member, 4000)
        registration = _pending()
        hold_for_registration(registration, member, price_cents=8500, shown_cents=4000)

        spend = hold_for_registration(registration, None, price_cents=8500, shown_cents=0)

        assert spend.card_cents == 8500
        assert not Credit.objects.held_by(registration).exists()
        assert Credit.objects.dollar_balance(member) == 4000
        registration.refresh_from_db()
        assert registration.credit_cents == 0

    def it_refuses_and_moves_nothing_when_the_balance_changed_since_the_page_was_drawn():
        member = _member()
        _give(member, 2500)
        registration = _pending()

        with pytest.raises(CreditChangedError, match="Your credit just changed"):
            hold_for_registration(registration, member, price_cents=8500, shown_cents=4000)

        assert not Credit.objects.held_by(registration).exists()
        assert Credit.objects.dollar_balance(member) == 2500

    def it_writes_nothing_without_a_member_or_a_hold():
        registration = _pending()
        spend = hold_for_registration(registration, None, price_cents=8500, shown_cents=0)
        assert spend.card_cents == 8500
        assert not Credit.objects.exists()

    def it_refuses_credit_shown_with_no_member_to_spend_it():
        with pytest.raises(CreditChangedError):
            hold_for_registration(_pending(), None, price_cents=8500, shown_cents=4000)


def describe_release_registration_hold():
    def it_deletes_the_held_lines_and_returns_what_they_held():
        member = _member()
        _give(member, 4000)
        registration = _pending()
        hold_for_registration(registration, member, price_cents=8500, shown_cents=4000)

        assert release_registration_hold(registration) == 4000

        assert registration.credit_cents == 0
        assert Credit.objects.dollar_balance(member) == 4000

    def it_goes_with_a_signup_stripe_refused():
        member = _member()
        _give(member, 4000)
        registration = _pending()
        hold_for_registration(registration, member, price_cents=8500, shown_cents=4000)

        registration.delete()

        assert Credit.objects.dollar_balance(member) == 4000


def describe_retake_for_paid_registration():
    def it_takes_the_planned_credit_again():
        member = _member()
        _give(member, 4000)
        registration = _pending()

        assert retake_for_paid_registration(registration, member_id=member.pk, cents=4000) == 4000

        assert registration.credit_cents == 4000
        assert Credit.objects.dollar_balance(member) == 0

    def it_takes_only_what_the_balance_still_holds():
        member = _member()
        _give(member, 1500)
        registration = _pending()

        assert retake_for_paid_registration(registration, member_id=member.pk, cents=4000) == 1500

        assert Credit.objects.dollar_balance(member) == 0

    def it_takes_nothing_from_an_empty_balance():
        member = _member()
        registration = _pending()

        assert retake_for_paid_registration(registration, member_id=member.pk, cents=4000) == 0

        assert not Credit.objects.exists()


def describe_the_words_of_a_class_spend():
    def it_names_the_class_the_credit_was_used_on():
        member = _member()
        _give(member, 4000)
        registration = _pending(class_offering__title="Wheel Throwing Basics")
        hold_for_registration(registration, member, price_cents=8500, shown_cents=4000)

        words = Credit.objects.recent_for(member)[0].words

        assert words.text == "Used on Wheel Throwing Basics"


def describe_two_tabs_spending_one_balance():
    @pytest.mark.postgres_only
    @pytest.mark.django_db(transaction=True)
    def it_lets_one_spend_it_and_tells_the_other_it_changed():
        MembershipPlanFactory()  # a transactional spec runs after a flush, which took the migrations' seeded plan
        member = _member("racer")
        _give(member, 4000)
        registrations = [_pending(), _pending()]
        start = threading.Barrier(len(registrations))
        outcomes: list[str] = []
        real_plan = credit_spend.plan_spend

        def slow_plan(*args: Any, **kwargs: Any) -> credit_spend.CreditSpend:
            # Inside the lock, after the balance was read: without the lock both would read $40 here.
            spend = real_plan(*args, **kwargs)
            time.sleep(0.3)
            return spend

        def tab(registration: Registration) -> None:
            try:
                start.wait()
                hold_for_registration(registration, member, price_cents=8500, shown_cents=4000)
                outcomes.append("held")
            except CreditChangedError as refusal:
                outcomes.append(str(refusal))
            finally:
                connection.close()

        with patch.object(credit_spend, "plan_spend", slow_plan):
            threads = [threading.Thread(target=tab, args=(registration,)) for registration in registrations]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        assert sorted(outcomes) == ["Your credit just changed. Check the total and try again.", "held"]
        assert Credit.objects.dollar_balance(member) == 0
        assert Credit.objects.filter(kind=Credit.Kind.SPENT).count() == 1

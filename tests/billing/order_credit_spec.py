"""One credit hold for a group order, split across its seats (#1671): ``hold_for_order`` and ``split_order_credit``."""

from __future__ import annotations

from typing import Any

import pytest
from django.contrib.auth.models import User
from django.db.models import Sum
from django.utils import timezone

from billing.credit_spend import hold_for_order, plan_spend, split_order_credit
from billing.exceptions import CreditChangedError
from billing.models import Credit, GiftCertificate
from classes.factories import ClassOfferingFactory, RegistrationFactory
from classes.models import Registration
from membership.models import Member

pytestmark = pytest.mark.django_db


def _seats(count: int) -> list[Registration]:
    offering = ClassOfferingFactory(price_cents=4500)
    return [RegistrationFactory(class_offering=offering, status=Registration.Status.PENDING) for _ in range(count)]


def _member(username: str = "kristen") -> Member:
    member: Member = User.objects.create_user(username=username, email=f"{username}@example.com").member  # type: ignore[attr-defined]
    return member


def _certificate(code: str, cents: int) -> GiftCertificate:
    certificate: GiftCertificate = GiftCertificate.objects.create(
        amount_cents=cents,
        recipient_name="Kristen Alvarez",
        recipient_email="kristen@example.com",
        from_name="Ana",
        buyer_name="Ana Ruiz",
        buyer_email="ana@example.com",
        code=code,
        issued_at=timezone.now(),
    )
    Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=cents, certificate=certificate, kind=Credit.Kind.BOUGHT)
    return certificate


def _spent(registration: Registration, **filters: Any) -> int:
    total = Credit.objects.filter(registration=registration, kind=Credit.Kind.SPENT, **filters).aggregate(
        total=Sum("amount")
    )["total"]
    return -int(total or 0)


def describe_split_order_credit():
    def it_spreads_the_credit_evenly_with_the_odd_cents_on_the_first_seats():
        seats = _seats(3)
        shares = split_order_credit(seats, plan_spend(13500, 10001))
        assert [share.code_cents + share.member_cents for share in shares] == [3334, 3334, 3333]

    def it_lets_the_gift_code_fill_seats_before_the_members_credit():
        seats = _seats(3)
        shares = split_order_credit(seats, plan_spend(13500, 5000, 6000))
        assert [(share.code_cents, share.member_cents) for share in shares] == [(3667, 0), (2333, 1334), (0, 3666)]


def describe_hold_for_order():
    def it_holds_nothing_without_credit_or_a_code():
        seats = _seats(2)
        spend, shares = hold_for_order(seats, None, price_cents=4500, shown_cents=0)
        assert spend.card_cents == 9000 and [share.member_cents for share in shares] == [0, 0]
        assert not Credit.objects.filter(kind=Credit.Kind.SPENT).exists()

    def it_refuses_a_plan_the_page_never_showed():
        with pytest.raises(CreditChangedError):
            hold_for_order(_seats(2), None, price_cents=4500, shown_cents=100)
        member = _member()
        Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=5000, member=member, kind=Credit.Kind.REDEEMED)
        with pytest.raises(CreditChangedError):
            hold_for_order(_seats(2), member, price_cents=4500, shown_cents=4000)

    def it_holds_each_seats_share_of_the_code_and_the_members_credit():
        member = _member()
        Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=5000, member=member, kind=Credit.Kind.REDEEMED)
        certificate = _certificate("PL-ORDR-0001", 6000)
        seats = _seats(3)

        spend, _shares = hold_for_order(
            seats, member, price_cents=4500, shown_cents=5000, certificate=certificate, code_shown_cents=6000
        )

        assert spend.card_cents == 2500
        assert [seat.credit_cents for seat in seats] == [3667, 3667, 3666]
        assert [_spent(seat, member__isnull=True) for seat in seats] == [3667, 2333, 0]
        assert [_spent(seat, member=member) for seat in seats] == [0, 1334, 3666]
        assert Credit.objects.dollar_balance(member) == 0
        assert Credit.objects.code_balance(certificate) == 0

    def it_draws_each_seat_from_what_a_certificate_still_holds():
        member = _member()
        first = _certificate("PL-ORDR-0002", 3000)
        second = _certificate("PL-ORDR-0003", 6000)
        for certificate in (first, second):
            certificate.redeem_to(member)
        seats = _seats(2)

        hold_for_order(seats, member, price_cents=4500, shown_cents=9000)

        assert _spent(seats[0], certificate=first) == 3000 and _spent(seats[0], certificate=second) == 1500
        assert _spent(seats[1], certificate=first) == 0 and _spent(seats[1], certificate=second) == 4500

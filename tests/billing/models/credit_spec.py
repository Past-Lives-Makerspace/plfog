"""The one credit ledger (#1490 part 1): every line has a unit, and a balance reads one unit only."""

from __future__ import annotations

import pytest
from django.db import IntegrityError, transaction

from billing.models import Credit
from membership.models import Equipment, EquipmentReservation, Member
from tests.membership.factories import EquipmentFactory, EquipmentReservationFactory, MemberFactory

pytestmark = pytest.mark.django_db


def _hours(equipment: Equipment, member: Member, minutes: int, **kwargs) -> Credit:
    kwargs.setdefault("kind", Credit.Kind.GRANTED)
    return Credit.objects.create(unit=Credit.Unit.HOURS, equipment=equipment, member=member, amount=minutes, **kwargs)


def _dollars(member: Member, cents: int, **kwargs) -> Credit:
    kwargs.setdefault("kind", Credit.Kind.GRANTED)
    return Credit.objects.create(unit=Credit.Unit.DOLLARS, member=member, amount=cents, **kwargs)


def _refused(**fields) -> None:
    with pytest.raises(IntegrityError), transaction.atomic():
        Credit.objects.create(member=MemberFactory(), kind=Credit.Kind.GRANTED, **fields)


def describe_the_database_constraints():
    def it_keeps_a_dollar_line_off_any_item():
        _refused(unit=Credit.Unit.DOLLARS, amount=500, equipment=EquipmentFactory())

    def it_puts_every_hours_line_on_an_item():
        _refused(unit=Credit.Unit.HOURS, amount=60)

    def it_refuses_a_line_of_zero_in_either_unit():
        _refused(unit=Credit.Unit.HOURS, amount=0, equipment=EquipmentFactory())
        _refused(unit=Credit.Unit.DOLLARS, amount=0)

    def it_refuses_a_line_with_no_known_unit():
        _refused(unit="euros", amount=500)

    def it_keeps_a_dollar_line_with_no_item_and_an_hours_line_on_one():
        member, router = MemberFactory(), EquipmentFactory()
        _dollars(member, 2500)
        _hours(router, member, 60)
        assert sorted(Credit.objects.values_list("unit", "equipment")) == [
            (Credit.Unit.DOLLARS, None),
            (Credit.Unit.HOURS, router.pk),
        ]


def describe_balances_never_mix_units():
    def it_reads_only_hours_lines_on_the_item_for_an_hours_balance():
        member, router, lathe = MemberFactory(), EquipmentFactory(), EquipmentFactory()
        _hours(router, member, 120)
        _hours(lathe, member, 60)
        _dollars(member, 5000)
        assert Credit.objects.balance_for(member, router) == 120

    def it_never_counts_a_dollar_line_as_a_bookings_credited_time():
        member, router = MemberFactory(), EquipmentFactory()
        booking = EquipmentReservationFactory(equipment=router, member=member)
        _dollars(member, 3000, kind=Credit.Kind.UNUSED, reservation=booking)
        _hours(router, member, 30, kind=Credit.Kind.UNUSED, reservation=booking)
        _dollars(member, 3000, kind=Credit.Kind.ENDED_EARLY, reservation=booking)
        assert Credit.objects.credited_on(booking) == 30
        row = EquipmentReservation.objects.with_credited_unused().get(pk=booking.pk)
        assert (row.credited_unused_minutes, row.has_ended_early) == (30, False)

    def it_leaves_a_member_with_only_dollars_off_who_has_credit():
        router = EquipmentFactory()
        _dollars(MemberFactory(), 5000)
        assert Credit.objects.holders(router) == []


def describe_str():
    def it_names_the_item_and_the_minutes_on_an_hours_line():
        member = MemberFactory(full_legal_name="Bramble Quist")
        line = _hours(EquipmentFactory(name="Quarrelwood Router"), member, -90, kind=Credit.Kind.SPENT)
        assert str(line) == f"Quarrelwood Router: {member.display_name} -90 min (Spent on a booking)"

    def it_shows_dollars_and_cents_on_a_dollar_line():
        member = MemberFactory(full_legal_name="Bramble Quist")
        assert str(_dollars(member, 2550)) == f"Dollars: {member.display_name} +$25.50 (Given by a manager)"

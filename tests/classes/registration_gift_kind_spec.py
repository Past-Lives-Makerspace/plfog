"""The payer record's two kinds (#1671): a gift, or a seat booked for someone in a group order."""

from __future__ import annotations

import pytest

from classes.factories import RegistrationFactory
from classes.models import Registration, RegistrationGift

pytestmark = pytest.mark.django_db


def _paid_for(kind: str) -> Registration:
    registration: Registration = RegistrationFactory(first_name="Sam", last_name="Okafor")
    RegistrationGift.objects.create(
        registration=registration,
        kind=kind,
        buyer_first_name="Kristen",
        buyer_last_name="Alvarez",
        buyer_email="k@example.com",
    )
    return Registration.objects.get(pk=registration.pk)


def describe_the_payer_record():
    def it_reads_a_group_seat_as_booked_never_as_a_gift():
        seat = _paid_for(RegistrationGift.Kind.GROUP_SEAT)
        assert seat.booked_by is not None and not seat.is_gift and seat.paid_by_someone_else
        assert str(seat.gift) == f"Seat booked by Kristen Alvarez for registration {seat.pk}"

    def it_reads_a_gift_as_a_gift_never_as_booked():
        gift = _paid_for(RegistrationGift.Kind.GIFT)
        assert gift.is_gift and gift.booked_by is None and gift.paid_by_someone_else
        assert str(gift.gift) == f"Gift from Kristen Alvarez for registration {gift.pk}"

    def it_reads_a_seat_its_attendee_bought_as_neither():
        own: Registration = RegistrationFactory()
        assert not own.is_gift and own.booked_by is None and not own.paid_by_someone_else

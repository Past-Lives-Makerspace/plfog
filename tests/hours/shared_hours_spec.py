"""An open window sharing its hours with other guilds' orientations and tours (#1489, Feedback #53).

One set holds Ceramics on Fixed start times, Printmaking on Any time in the window, and Tours, all
from 10 to 2. Nothing stops the set saving; once anything inside it is booked, the busy rule
(``hours.busy``) holds that hour for the person, so every other kind on the set drops it.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any

import pytest
from django.db import transaction
from django.utils import timezone

from hours.edit import HoursEdit, OrientationOffer, Owner, TourOffer, owner_key
from hours.models import TimeKey
from membership import orientations
from membership.models import (
    Member,
    OrientationAvailability,
    OrientationAvailabilityBlock,
    OrientationBooking,
    OrientationSlot,
)
from tests.membership.factories import (
    GuildFactory,
    GuildOrientationSettingsFactory,
    MemberFactory,
    OrientationBookingFactory,
    OrientationTypeFactory,
)
from tests.tours.conftest import make_guide
from tests.tours.factories import TourBookingFactory
from tours.availability import open_tours

pytestmark = pytest.mark.django_db

OPEN = OrientationAvailability.BookingStyle.OPEN


def _day() -> date:
    """A day ten days ahead: inside generation's window and past any booking notice."""
    return timezone.localdate() + timedelta(days=10)


def _at(hour: int) -> datetime:
    return timezone.make_aware(datetime.combine(_day(), time(hour)))


def _guild(person: Member, name: str) -> Owner:
    guild = GuildFactory(name=name, guild_lead=person)
    GuildOrientationSettingsFactory(guild=guild)
    OrientationTypeFactory(guild=guild, name=f"{name} Intro", duration_minutes=60)
    return Owner(owner_key(guild.pk, None), guild, None)


def _shared_set() -> dict[str, Any]:
    """Amber's one set: Ceramics fixed hourly, Printmaking Any orientation, Tours, 10 AM to 2 PM."""
    amber = make_guide()
    ceramics, printing = _guild(amber, "Ceramics Guild"), _guild(amber, "Printmaking Guild")
    key = TimeKey(
        date=_day(),
        weekday=_day().weekday(),
        cadence=OrientationAvailability.Cadence.WEEKLY,
        anchor_date=None,
        last_of_month=False,
        start_time=time(10),
        end_time=time(14),
    )
    offers = [
        OrientationOffer(owner=ceramics, on=True, orientation_type=ceramics.types().first(), slot_minutes=60),
        OrientationOffer(owner=printing, on=True, orientation_type=None, booking_style=OPEN),
    ]
    with transaction.atomic():
        HoursEdit(amber, None, key, TourOffer(60, 4), offers).save()
    return {
        "amber": amber,
        "fixed": {timezone.localtime(slot.starts_at).hour: slot for slot in OrientationSlot.objects.all()},
        "window": OrientationAvailabilityBlock.objects.get(),
        "printing_type": printing.types().first(),
    }


def _bookable_hours() -> list[int]:
    """Ceramics' fixed times members can book (a window's carved slot is not one of them)."""
    fixed = OrientationSlot.objects.bookable().filter(block__isnull=True)
    return sorted(timezone.localtime(slot.starts_at).hour for slot in fixed)


def _free(window: OrientationAvailabilityBlock) -> list[tuple[datetime, datetime]]:
    return OrientationAvailabilityBlock.free_intervals_by_block([window])[window.pk]


def _tour_hours(guide: Member) -> list[int]:
    return [timezone.localtime(tour.starts_at).hour for tour in open_tours(_day(), _day(), guide=guide, staff=True)]


def describe_one_set_shared_by_a_window_fixed_times_and_tours():
    def it_offers_every_kind_over_the_whole_set_while_nothing_is_booked():
        shared = _shared_set()
        assert _bookable_hours() == [10, 11, 12, 13]
        assert _free(shared["window"]) == [(_at(10), _at(14))]
        assert _tour_hours(shared["amber"]) == [10, 11, 12, 13]

    def it_holds_a_window_booking_against_the_fixed_times_and_the_tours():
        shared = _shared_set()
        booking = orientations.request_block_orientation(
            shared["window"], MemberFactory(), _at(11), orientation_type=shared["printing_type"]
        )
        assert booking.status in (OrientationBooking.Status.REQUESTED, OrientationBooking.Status.CONFIRMED)
        assert 11 not in _bookable_hours() and 10 in _bookable_hours()
        assert _free(shared["window"]) == [(_at(10), _at(11)), (_at(12), _at(14))]
        assert _tour_hours(shared["amber"]) == [10, 12, 13]

    def it_cuts_a_booked_fixed_time_out_of_the_window_and_the_tours():
        shared = _shared_set()
        OrientationBookingFactory(slot=shared["fixed"][12], status=OrientationBooking.Status.CONFIRMED)
        assert _free(shared["window"]) == [(_at(10), _at(12)), (_at(13), _at(14))]
        assert _tour_hours(shared["amber"]) == [10, 11, 13]
        # The booked time keeps selling its own seats.
        assert 12 in _bookable_hours()

    def it_cuts_a_booked_tour_out_of_both_orientations():
        shared = _shared_set()
        TourBookingFactory(guide=shared["amber"], starts_at=_at(13), ends_at=_at(14))
        assert _bookable_hours() == [10, 11, 12]
        assert _free(shared["window"]) == [(_at(10), _at(13))]

"""Builders for the room clash specs (#1952): one of each thing that can use a Location, at a known time.

Every time is on :func:`the_day`, always a month or more ahead, so a spec passes on any date it runs.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from itertools import count
from typing import Any

from django.utils import timezone

from classes.factories import ClassOfferingFactory, ClassSessionFactory
from classes.models import ClassOffering
from membership.models import CommunityEvent, Equipment, EquipmentReservation, Guild, Location, OrientationBooking
from tests.membership.factories import (
    CommunityEventFactory,
    EquipmentFactory,
    EquipmentHoursFactory,
    EquipmentReservationFactory,
    GuildFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)


#: Two classes here may share a title, so the slug is numbered.
_numbers = count(1)


def the_day(plus: int = 0) -> date:
    """The 10th of a month, one to three months ahead, plus some days: always inside a room's booking horizon."""
    ahead = timezone.localdate() + timedelta(days=31)
    return (ahead.replace(day=1) + timedelta(days=32)).replace(day=10) + timedelta(days=plus)


def at(hour: int, minute: int = 0, *, plus: int = 0) -> datetime:
    return timezone.make_aware(datetime.combine(the_day(plus), time(hour, minute)))


def label(plus: int = 0) -> str:
    """The day as the messages write it: "Wed, Jan 13"."""
    return f"{the_day(plus):%a, %b} {the_day(plus).day}"


def a_class(
    area: Location | None, start: datetime, end: datetime, *, title: str = "Figure Drawing", **fields: Any
) -> ClassOffering:
    fields = {"status": ClassOffering.Status.PUBLISHED, "space_open": False, **fields}
    offering = ClassOfferingFactory(area=area, title=title, slug=f"room-class-{next(_numbers)}", **fields)
    ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=end)
    return offering


def an_event(
    area: Location | None, start: datetime, end: datetime, *, title: str = "Glass Night", **fields: Any
) -> CommunityEvent:
    fields = {"space_open": False, **fields}
    return CommunityEventFactory(area=area, title=title, starts_at=start, ends_at=end, **fields)


def an_orientation(area: Location, start: datetime, end: datetime, **fields: Any) -> OrientationBooking:
    orientation_type = OrientationTypeFactory(name="Lathe Basics", area=area)
    status = fields.pop("status", OrientationBooking.Status.CONFIRMED)
    slot = OrientationSlotFactory(
        guild=orientation_type.guild, orientation_type=orientation_type, starts_at=start, ends_at=end, **fields
    )
    return OrientationBookingFactory(slot=slot, status=status)


def a_room(area: Location, *, name: str = "The Studio", guild: Guild | None = None, **fields: Any) -> Equipment:
    """An item that reserves the whole of ``area``, open 8 AM to 10 PM every day."""
    room = EquipmentFactory(
        name=name,
        kind=Equipment.Kind.ROOM,
        area=area,
        guild=guild or area.guild or GuildFactory(),
        reserves_location=True,
        max_advance_days=90,
        max_duration_minutes=480,
        **fields,
    )
    for weekday in range(7):
        EquipmentHoursFactory(equipment=room, weekday=weekday, start_time=time(8), end_time=time(22))
    return room


def a_booking(equipment: Equipment, start: datetime, end: datetime, **fields: Any) -> EquipmentReservation:
    fields = {"purpose": "Print swap", **fields}
    return EquipmentReservationFactory(equipment=equipment, starts_at=start, ends_at=end, **fields)

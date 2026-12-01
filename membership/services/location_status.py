"""Whether each of a guild's locations has nothing on, or something on that leaves it open or closes it (#616, #512).

One function, :func:`guild_location_statuses`, feeds the light on the guild page: green while
nothing is on now, yellow while everything on now leaves the space open to others, red while
anything on now closes it. The booking's own "space still open" checkbox decides; seats are
never read. It reads four sources, each in one query whatever the number of locations:

- sessions of published classes (``ClassOffering.area``); a private class counts but is named
  only "Private class",
- orientation slots that are not cancelled and hold at least one active booking
  (``OrientationType.area``; a slot takes its type's location),
- published events, a repeating one through :meth:`CommunityEvent.occurrences_in`
  (``CommunityEvent.area``); studio hours are left out, because they are the guild's own
  open hours rather than something that takes the area away from members,
- confirmed equipment reservations (``Equipment.area``; a reservation takes its equipment's).

A location also counts what happens in the locations it shares space with. The title shown is
the class title, the orientation type's name, the event title, or "Reserved: <equipment>";
never a member's name.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from django.db.models import Exists, F, OuterRef, Prefetch, Q
from django.db.models import TextChoices
from django.utils import timezone

if TYPE_CHECKING:
    from membership.models import Guild, Location

#: What a private class is called on the light. It still takes the area, but its title stays off the
#: guild page, which also renders on the public guilds site, as it stays off every other public surface.
PRIVATE_CLASS_TITLE = "Private class"

#: The longest a class session can run and still be a session. Legacy "pick your date" classes store
#: their whole booking window (a month) as one session; that is a date range, not the room in use.
LONGEST_CLASS_SESSION = timedelta(hours=12)


class Light(TextChoices):
    """The three states of a location's light (#512 part 4)."""

    FREE = "free", "Available"
    OPEN = "open", "On now, open to others"
    CLOSED = "closed", "On now, closed to others"


@dataclass(frozen=True)
class AreaActivity:
    """One thing using a location for a stretch of time."""

    location_id: int
    title: str
    starts_at: datetime
    ends_at: datetime
    space_open: bool
    space_note: str


@dataclass(frozen=True)
class LocationStatus:
    """A location's light and the activity that set it (``None`` when free)."""

    location: Location
    light: str
    activity: AreaActivity | None
    now: datetime

    @property
    def message(self) -> str:
        """The line shown beside the light; none while free, where the green light says it alone."""
        if self.activity is None:
            return ""
        until = _time_label(self.activity.ends_at, self.now)
        state = "still open" if self.light == Light.OPEN else "closed"
        return f"On now: {self.activity.title} until {until}. The space is {state} to others."

    @property
    def note(self) -> str:
        """The open booking's note, shown under the message; nothing while the space is closed or free."""
        return self.activity.space_note if self.activity is not None and self.light == Light.OPEN else ""


def _time_label(when: datetime, now: datetime) -> str:
    """Portland clock time, with the date when it is not today ("3:30 PM", "Oct 6, 9:00 AM")."""
    local = timezone.localtime(when)
    clock = local.strftime("%-I:%M %p")
    if local.date() == timezone.localtime(now).date():
        return clock
    return f"{local.strftime('%b %-d')}, {clock}"


def _class_activities(area_ids: set[int], now: datetime) -> list[AreaActivity]:
    """Sessions of published classes on now; demo classes follow the catalog gate."""
    from classes.models import DEMO_SLUG_PREFIX, ClassOffering, ClassSession
    from core.models import SiteConfiguration

    sessions = ClassSession.objects.filter(
        class_offering__area_id__in=area_ids,
        class_offering__status=ClassOffering.Status.PUBLISHED,
        starts_at__lte=now,
        ends_at__gt=now,
        ends_at__lte=F("starts_at") + LONGEST_CLASS_SESSION,
    ).select_related("class_offering")
    if not SiteConfiguration.load().display_demo_classes:
        sessions = sessions.exclude(class_offering__slug__startswith=DEMO_SLUG_PREFIX)
    return [
        AreaActivity(
            location_id=session.class_offering.area_id,  # type: ignore[arg-type]  # filtered non null above
            title=PRIVATE_CLASS_TITLE if session.class_offering.is_private else session.class_offering.title,
            starts_at=session.starts_at,
            ends_at=session.ends_at,
            space_open=session.class_offering.space_open,
            space_note=session.class_offering.space_note,
        )
        for session in sessions
    ]


def _orientation_activities(area_ids: set[int], now: datetime) -> list[AreaActivity]:
    """Uncancelled orientation slots with at least one active booking, on now."""
    from membership.models import OrientationBooking, OrientationSlot

    booked = OrientationBooking.objects.active().filter(slot=OuterRef("pk"))
    slots = (
        OrientationSlot.objects.filter(
            orientation_type__area_id__in=area_ids,
            is_cancelled=False,
            starts_at__lte=now,
            ends_at__gt=now,
        )
        .filter(Exists(booked))
        .select_related("orientation_type")
    )
    return [
        AreaActivity(
            location_id=slot.orientation_type.area_id,  # type: ignore[arg-type]  # filtered non null above
            title=slot.orientation_type.name,
            starts_at=slot.starts_at,
            ends_at=slot.ends_at,
            space_open=slot.space_open,
            space_note=slot.space_note,
        )
        for slot in slots
    ]


def _event_activities(area_ids: set[int], now: datetime) -> list[AreaActivity]:
    """Published events on now; a repeating one is expanded by its own occurrences_in."""
    from membership.models import CommunityEvent

    none = CommunityEvent.Recurrence.NONE
    events = (
        CommunityEvent.objects.published()
        .exclude(event_type=CommunityEvent.EventType.STUDIO_HOURS)
        .filter(area_id__in=area_ids)
        .filter(Q(recurrence=none, starts_at__lte=now, ends_at__gt=now) | (~Q(recurrence=none) & Q(starts_at__lte=now)))
    )
    # An occurrence that began yesterday evening can still be running now, so the expansion
    # starts a day back; overlap with the window is what decides.
    first_day = timezone.localtime(now).date() - timedelta(days=1)
    last_day = timezone.localtime(now).date()
    activities: list[AreaActivity] = []
    for event in events:
        duration = event.ends_at - event.starts_at
        starts = [event.starts_at] if event.recurrence == none else event.occurrences_in(first_day, last_day)
        for start in starts:
            end = start + duration
            if start <= now < end:
                activities.append(
                    AreaActivity(
                        location_id=event.area_id,  # type: ignore[arg-type]  # filtered non null above
                        title=event.title,
                        starts_at=start,
                        ends_at=end,
                        space_open=event.space_open,
                        space_note=event.space_note,
                    )
                )
    return activities


def _reservation_activities(area_ids: set[int], now: datetime) -> list[AreaActivity]:
    """Confirmed equipment reservations and blocks on now. The member who reserved is never read.

    A manager's block (#657) keeps the area busy too, titled "Held" so it never reads as a member's booking.
    A season reservation (#1095) is left out: a bed held for months says nothing about who is there now.
    """
    from membership.models import EquipmentReservation

    reservations = (
        EquipmentReservation.objects.confirmed()
        .filter(equipment__area_id__in=area_ids, is_season=False, starts_at__lte=now, ends_at__gt=now)
        .select_related("equipment")
    )
    return [
        AreaActivity(
            location_id=reservation.equipment.area_id,  # type: ignore[arg-type]  # filtered non null above
            title=f"{'Held' if reservation.is_block else 'Reserved'}: {reservation.equipment.name}",
            starts_at=reservation.starts_at,
            ends_at=reservation.ends_at,
            space_open=reservation.space_open,
            space_note=reservation.space_note,
        )
        for reservation in reservations
    ]


def _status_for(location: Location, activities: list[AreaActivity], now: datetime) -> LocationStatus:
    """Pick the light from what is on now in this location and the ones it shares space with.

    One booking that closes the space makes it red, however many others leave it open; of the
    bookings that decide, the one ending last names how long it stays that way.
    """
    if not activities:
        return LocationStatus(location=location, light=Light.FREE, activity=None, now=now)
    closing = [activity for activity in activities if not activity.space_open]
    deciding = closing or activities
    latest = max(deciding, key=lambda activity: activity.ends_at)
    return LocationStatus(location=location, light=Light.CLOSED if closing else Light.OPEN, activity=latest, now=now)


def guild_location_statuses(guild: Guild, now: datetime | None = None) -> list[LocationStatus]:
    """The light for each of the guild's active locations, in name order.

    Empty (after one query) when the guild has no active location. Otherwise a fixed number of
    queries: the locations with their linked ones, then one per source.

    Args:
        guild: The guild whose page is rendering.
        now: The moment to judge against; the current time when omitted (specs pin it).

    Returns:
        One :class:`LocationStatus` per active location of the guild.
    """
    from membership.models import Location

    now = now or timezone.now()
    locations = list(
        Location.objects.active()
        .filter(guild=guild)
        .prefetch_related(Prefetch("shares_space_with", queryset=Location.objects.order_by()))
    )
    if not locations:
        return []
    covered: dict[int, set[int]] = {
        location.pk: {location.pk, *(linked.pk for linked in location.shares_space_with.all())}
        for location in locations
    }
    area_ids = set().union(*covered.values())
    activities = [
        *_class_activities(area_ids, now),
        *_orientation_activities(area_ids, now),
        *_event_activities(area_ids, now),
        *_reservation_activities(area_ids, now),
    ]
    return [
        _status_for(
            location,
            [activity for activity in activities if activity.location_id in covered[location.pk]],
            now,
        )
        for location in locations
    ]

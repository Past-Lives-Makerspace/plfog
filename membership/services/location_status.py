"""Whether each of a guild's locations has nothing on, or something on that leaves it open or closes it (#616, #512).

One function, :func:`guild_location_statuses`, feeds the light on the guild page: green while
nothing is on now, yellow while everything on now leaves the space open to others, red while
anything on now closes it. The booking's own "space still open" checkbox decides; seats are
never read. What is on comes from
``membership.services.location_activity``, the reader the clash check shares.

A location also counts what happens in the locations it shares space with.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from django.db.models import Prefetch, TextChoices
from django.utils import timezone

from membership.services.location_activity import AreaActivity, Span, activities_in

if TYPE_CHECKING:
    from membership.models import Guild, Location


class Light(TextChoices):
    """The three states of a location's light (#512 part 4)."""

    FREE = "free", "Available"
    OPEN = "open", "On now, open to others"
    CLOSED = "closed", "On now, closed to others"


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
    # The shortest stretch that starts now: on at this very moment, its own start included.
    activities = activities_in(area_ids, [Span.of(now, now + timedelta.resolution)], held=False)
    return [
        _status_for(
            location,
            [activity for activity in activities if activity.location_id in covered[location.pk]],
            now,
        )
        for location in locations
    ]

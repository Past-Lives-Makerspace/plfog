"""The one answer to "is this location free then?", for reservations, events and classes (#1952).

:func:`check_room` takes a location and the times somebody wants and returns a :class:`RoomCheck`: what is
using the location, or one sharing its floor, at those times. Something that closes the space refuses them;
something open to others, a reservation of one tool, or a proposal from someone not trusted with the room,
only warns. The live panel on a form, the form's own
check and the save all read this one function, so they cannot disagree.

**Newly taken times only.** ``held`` names the times the record being saved holds there already. Those are
never checked, so an unrelated edit of something that overlaps still saves, and times already over are
never checked either.

**Two years ahead, and no further.** :data:`ROOM_HORIZON` bounds every check, whoever asks: a date past it is
not checked at all, and a longer span is checked up to it. Inside it nothing is left out.

**The save checks again under a lock.** :func:`lock_floor` locks the location and those sharing its floor,
lowest pk first. Any two bookings that could clash share at least one of those rows, so of two saves for one
time the second waits, then reads the first. It is always the first lock a transaction takes: before a
member, an item of equipment, a class or an event.

Background jobs and calendar syncs never come here.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from membership.services.location_activity import ActivityKind, AreaActivity, Owner, Span, activities_in

if TYPE_CHECKING:
    from membership.models import Location

#: How far from now a Location is checked; dates past it are not. Longer than
#: ``CommunityEvent.ROOM_CHECK_AHEAD``, the stretch a repeating event is checked over.
ROOM_HORIZON = timedelta(days=731)

#: The most dates one check takes, far above any real class or a year of a daily event. More than this is
#: refused out loud, never cut short.
MOST_DATES = 1000

#: Dates closer together than this are read in one stretch. The gap between dates further apart is never read,
#: so a check has at most about one stretch a month up to the horizon.
WINDOW_GAP = timedelta(days=31)

TOO_MANY_DATES = f"That is too many dates to check at once. Keep it to {MOST_DATES} or fewer."

#: How many things a message names before it says how many more there are.
NAMED_AT_MOST = 5


def _clock(when: datetime) -> str:
    return timezone.localtime(when).strftime("%-I:%M %p")


def _day(when: datetime) -> str:
    return timezone.localtime(when).strftime("%a, %b %-d")


def _same_day(starts_at: datetime, ends_at: datetime) -> bool:
    return timezone.localdate(starts_at) == timezone.localdate(ends_at)


@dataclass(frozen=True)
class RoomClash:
    """One thing using the location at one of the times wanted."""

    wanted: Span
    activity: AreaActivity
    #: The location it is in, when that is another one on the same floor; "" when it is the one wanted.
    elsewhere: str

    @property
    def name(self) -> str:
        """The title, or what a whole location was reserved for."""
        return self.activity.purpose or self.activity.title

    @property
    def when(self) -> str:
        """Its own times: "Wed, Jan 13, 7:00 PM to 9:00 PM"."""
        starts_at, ends_at = self.activity.starts_at, self.activity.ends_at
        end = _clock(ends_at) if _same_day(starts_at, ends_at) else f"{_day(ends_at)}, {_clock(ends_at)}"
        return f"{_day(starts_at)}, {_clock(starts_at)} to {end}"

    @property
    def what(self) -> str:
        """Its kind when it takes the space, else that it is open to others; with the location when it is another."""
        kind = ActivityKind(self.activity.kind)
        if self.activity.is_only_asked_for and not self.activity.space_open:
            return f"Waiting for review in {self.elsewhere}" if self.elsewhere else "Waiting for review"
        label = str(kind.label) if self.activity.closes_space or kind == ActivityKind.TOOL else "Open to others"
        return f"{label} in {self.elsewhere}" if self.elsewhere else label

    @property
    def sentence(self) -> str:
        """The whole clash in one line, for a message that has no list."""
        return f"{self.name}, {self.when}"


@dataclass(frozen=True)
class RoomCheck:
    """What is at a location at the times wanted, and how to say it to the person wanting them."""

    location: Location | None = None
    #: What is being saved: a class, an event or a reservation.
    kind: str = ActivityKind.EVENT
    #: The first :data:`NAMED_AT_MOST` things that refuse the save, each closing the space; counted in full below.
    taken: tuple[RoomClash, ...] = ()
    #: The first that only warn: each leaves the space open, is one tool, or only asks for the room.
    shared: tuple[RoomClash, ...] = ()
    taken_total: int = 0
    shared_total: int = 0
    #: How many of the dates wanted each kind falls on.
    taken_dates: int = 0
    shared_dates: int = 0
    #: How many dates the thing being saved has.
    dates: int = 1
    #: A class draft saves over a clash, so its message says so.
    is_draft: bool = False
    #: More dates than one check takes: nothing was read, and a save is refused.
    too_many: bool = False

    @property
    def refuses(self) -> bool:
        """Whether a save must not go ahead."""
        return self.too_many or bool(self.taken)

    @property
    def shown(self) -> tuple[RoomClash, ...]:
        """What the message is about: what refuses, or the warnings when nothing does."""
        return self.taken or self.shared

    @property
    def listed(self) -> tuple[RoomClash, ...]:
        """What the message names, one by one."""
        return self.shown

    @property
    def unlisted(self) -> int:
        """How many more there are than the message names."""
        return (self.taken_total if self.taken else self.shared_total) - len(self.shown)

    @property
    def _dates_hit(self) -> int:
        return self.taken_dates if self.taken else self.shared_dates

    @property
    def _place(self) -> str:
        """The location's name; the one they would share reads "the Common Area"."""
        name = str(self.location)
        if self.taken or name.lower().startswith("the "):
            return name
        return f"the {name}"

    @property
    def title(self) -> str:
        """ "Visual Arts is taken on 1 of your 3 dates." or "You would share the Common Area from 5:00 PM to 7:00 PM." """
        lead = f"{self._place} is taken" if self.taken else f"You would share {self._place}"
        return f"{lead} {self._when_hit}."

    @property
    def _when_hit(self) -> str:
        if self.dates > 1 and self.kind == ActivityKind.CLASS:
            return f"on {self._dates_hit} of your {self.dates} dates"
        if self.dates > 1:
            return f"on {self._dates_hit} date{'' if self._dates_hit == 1 else 's'} of this event"
        only = self.shown[0].activity
        if len(self.shown) == 1 and not self.unlisted and _same_day(only.starts_at, only.ends_at):
            return f"from {_clock(only.starts_at)} to {_clock(only.ends_at)}"
        return "at that time"

    @property
    def next_step(self) -> str:
        """What the person can do about it."""
        if not self.taken:
            own = {ActivityKind.CLASS: "your class", ActivityKind.EVENT: "your event"}.get(
                ActivityKind(self.kind), "you"
            )
            return f"That is fine if {own} can share the space."
        if self.kind != ActivityKind.CLASS:
            return "Pick another time or location. Your other changes are still here."
        change = "that date" if self._dates_hit == 1 else "those dates"
        kept = "You can still save a draft." if self.is_draft else "Your other changes are still here."
        return f"Change {change} or pick another location. {kept}"

    @property
    def summary(self) -> str:
        """The title and everything it lists, in one line, for a toast or the API."""
        named = "; ".join(clash.sentence for clash in self.listed)
        more = f"; and {self.unlisted} more" if self.unlisted else ""
        return f"{self.title.removesuffix('.')}: {named}{more}."

    @property
    def refusal(self) -> str:
        """The one line a refused save says where there is no panel."""
        if self.too_many:
            return TOO_MANY_DATES
        change = "Pick another time" if self.kind != ActivityKind.CLASS else "Change the date"
        place = "" if self.kind == ActivityKind.RESERVATION else " or location"
        return f"{self.summary} {change}{place}."


#: Nothing in the way.
ROOM_FREE = RoomCheck()


class RoomTakenError(ValidationError):
    """A save refused because something that closes the space is there. ``check`` says what."""

    def __init__(self, check: RoomCheck) -> None:
        super().__init__(check.refusal)
        self.check = check


def _windows(spans: list[Span], now: datetime, horizon: datetime) -> list[Span]:
    """The stretches to read for these sorted spans: cut to now and the horizon, near ones joined, far gaps left out."""
    windows: list[Span] = []
    for span in spans:
        starts_at, ends_at = max(span.starts_at, now), min(span.ends_at, horizon)
        if windows and starts_at - windows[-1].ends_at <= WINDOW_GAP:
            windows[-1] = Span(windows[-1].starts_at, max(windows[-1].ends_at, ends_at))
        else:
            windows.append(Span(starts_at, ends_at))
    return windows


def check_room(
    location_id: int | None,
    wanted: Iterable[Span],
    *,
    owner: Owner,
    held: Collection[Span] = (),
    dates: int = 1,
    is_draft: bool = False,
    names_all: bool = False,
    replacing: int | None = None,
) -> RoomCheck:
    """What is using a location, or one sharing its floor, at the times wanted.

    A fixed number of queries however many times are wanted or things are found, and none at all when there
    is no location or nothing new to check. Nothing past :data:`ROOM_HORIZON` is read, so a date beyond it is
    not checked; more than :data:`MOST_DATES` dates is refused (``too_many``) rather than checked in part.

    Args:
        location_id: The location wanted; None is always free.
        wanted: The times wanted.
        owner: The record being saved (pk 0 when it is new). Its own bookings never clash with it.
        held: Times that record holds there already; never checked again.
        dates: How many dates the record has in all, for the message.
        is_draft: Whether it may be saved as a draft over a clash, for the message.
        names_all: Keep every clash, not the first few a message names: a room's schedule draws its whole day.
        replacing: The reservation whose time the record takes over (Make It an Event), the one thing ignored.
    """
    now = timezone.now()
    horizon = now + ROOM_HORIZON
    spans = sorted(
        {span for span in wanted if now < span.ends_at > span.starts_at and span.starts_at < horizon} - set(held)
    )
    if location_id is None or not spans:
        return ROOM_FREE
    if len(spans) > MOST_DATES:
        return RoomCheck(kind=ActivityKind(owner.kind), dates=dates, too_many=True)
    from membership.models import Location

    location = Location.objects.prefetch_related("shares_space_with").get(pk=location_id)
    names = {linked.pk: linked.name for linked in location.shares_space_with.all()}
    found = activities_in({location.pk, *names}, _windows(spans, now, horizon), held=True)
    others = (use for use in found if use.owner != owner and not (replacing and use.reservation_id == replacing))
    found = sorted(others, key=lambda use: (use.starts_at, use.ends_at))
    kept: dict[bool, list[RoomClash]] = {True: [], False: []}
    totals, hit_dates = {True: 0, False: 0}, {True: 0, False: 0}
    for span in spans:
        hits = [use for use in found if span.overlaps(use.starts_at, use.ends_at)]
        for closes in (True, False):
            uses = [use for use in hits if use.closes_space is closes]
            totals[closes] += len(uses)
            hit_dates[closes] += bool(uses)
            # Counted in full, kept only as far as anything names them: a year of dates may meet a daily event.
            room = len(uses) if names_all else NAMED_AT_MOST - len(kept[closes])
            kept[closes] += [
                RoomClash(wanted=span, activity=use, elsewhere=names.get(use.location_id, "")) for use in uses[:room]
            ]
    return RoomCheck(
        location=location,
        kind=ActivityKind(owner.kind),
        taken=tuple(kept[True]),
        shared=tuple(kept[False]),
        taken_total=totals[True],
        shared_total=totals[False],
        taken_dates=hit_dates[True],
        shared_dates=hit_dates[False],
        dates=dates,
        is_draft=is_draft,
    )


def lock_floor(*location_ids: int | None) -> None:
    """Lock each location and those sharing its floor until the transaction ends, lowest pk first.

    Take it before any other lock, and name every location at once. ``no_key`` leaves other transactions free
    to save rows that only point at the location.
    """
    wanted = {location_id for location_id in location_ids if location_id is not None}
    if not wanted:
        return
    from membership.models import Location

    linked = Location.shares_space_with.through.objects.filter(from_location_id__in=wanted)
    floor = {*wanted, *linked.values_list("to_location_id", flat=True)}
    # list() runs it: the rows are wanted only for their locks.
    list(Location.objects.select_for_update(no_key=True).filter(pk__in=floor).order_by("pk").values_list("pk"))


@contextmanager
def taking_room(
    location_id: int | None,
    wanted: Collection[Span],
    *,
    owner: Owner,
    held: Collection[Span] = (),
    dates: int = 1,
    replacing: int | None = None,
) -> Iterator[RoomCheck]:
    """Save the body's rows only if the times are still free: one transaction, the floor locked, checked inside it.

    With no location, or nothing newly taken, the body runs as if this were not here: no transaction, no lock.

    Raises:
        RoomTakenError: Something closes the space at one of those times. The body never ran.
    """
    if location_id is None or not set(wanted) - set(held):
        yield ROOM_FREE
        return
    with transaction.atomic():
        lock_floor(location_id)
        check = check_room(location_id, wanted, owner=owner, held=held, dates=dates, replacing=replacing)
        if check.refuses:
            raise RoomTakenError(check)
        yield check

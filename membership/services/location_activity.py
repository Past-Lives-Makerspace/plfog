"""What uses a location over a span of time: the one reader of its four sources (#616, #1952).

:func:`activities_in` feeds both the guild page's light (``membership.services.location_status``,
which asks about this moment) and the clash check (``membership.services.room_clashes``, which asks about
the times somebody wants). Each source is one query whatever the number of locations or bookings:

- sessions of published classes (``ClassOffering.area``); a private class counts but is named
  only "Private class",
- orientation slots that are not cancelled and hold at least one active booking
  (``OrientationType.area``; a slot takes its type's location),
- events, a repeating one through :meth:`CommunityEvent.occurrences_in` (``CommunityEvent.area``);
  studio hours are left out, because they are the guild's own open hours rather than something
  that takes the area away from members,
- equipment reservations and holds (``Equipment.area``; a reservation takes its equipment's).

The title is the class title, the orientation type's name, the event title, or "Reserved: <equipment>";
never a member's name.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from functools import reduce
from operator import or_
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, NamedTuple, Self

from django.db.models import Exists, F, OuterRef, Q, TextChoices

if TYPE_CHECKING:
    from membership.models import CommunityEvent

#: What a private class is called. It still takes the area, but its title stays off the guild page
#: and out of every clash message, as it stays off every public surface.
PRIVATE_CLASS_TITLE = "Private class"

#: What an event members cannot see yet is called: one waiting for review, or scheduled for later.
UNPUBLISHED_EVENT_TITLE = "Event not on the Calendar yet"

#: The longest a class session can run and still be a session. Legacy "pick your date" classes store
#: their whole booking window (a month) as one session; that is a date range, not the room in use.
LONGEST_CLASS_SESSION = timedelta(hours=12)


def _utc(when: datetime) -> datetime:
    """``when`` in UTC, held at the ends of the calendar: a typed year 9999 or 1 has no UTC moment past them."""
    try:
        return when.astimezone(UTC)
    except OverflowError:
        return (datetime.max if when.year > 1 else datetime.min).replace(tzinfo=UTC)


class Span(NamedTuple):
    """A stretch of time ``[starts_at, ends_at)``, in UTC so two spans compare and hash by the instant."""

    starts_at: datetime
    ends_at: datetime

    @classmethod
    def of(cls, starts_at: datetime, ends_at: datetime) -> Self:
        return cls(_utc(starts_at), _utc(ends_at))

    def to_the_minute(self) -> Self:
        """The span without seconds, for a booking: a form posts a stored 8:59:59 PM back as 8:59 PM, the same time."""
        return self._replace(
            starts_at=self.starts_at.replace(second=0, microsecond=0),
            ends_at=self.ends_at.replace(second=0, microsecond=0),
        )

    def overlaps(self, starts_at: datetime, ends_at: datetime) -> bool:
        """Whether the two share any time; one ending exactly when the other starts does not."""
        return self.starts_at < ends_at and self.ends_at > starts_at


class ActivityKind(TextChoices):
    """What is using the location, as a clash names it."""

    CLASS = "class", "Class"
    EVENT = "event", "Event"
    ORIENTATION = "orientation", "Orientation"
    RESERVATION = "reservation", "Reservation"
    TOOL = "tool", "Tool reservation"


class Owner(NamedTuple):
    """The record an activity belongs to: a class, an event, an orientation slot or an item of equipment."""

    kind: str
    pk: int


@dataclass(frozen=True)
class AreaActivity:
    """One thing using a location for a stretch of time."""

    location_id: int
    title: str
    starts_at: datetime
    ends_at: datetime
    space_open: bool
    space_note: str
    kind: str
    owner: Owner
    #: What a reservation of a whole location was made for; blank on everything else.
    purpose: str = ""
    #: A proposal from someone not trusted with the room: it asks for the room and holds nothing until approved.
    is_only_asked_for: bool = False
    #: The reservation or hold it is, for an event taking that one's place (#1952); 0 on everything else.
    reservation_id: int = 0

    @property
    def closes_space(self) -> bool:
        """Whether it keeps others out. One person on one machine never takes the whole room (#1952)."""
        return not (self.space_open or self.is_only_asked_for or self.kind == ActivityKind.TOOL)


def _running_in(windows: Sequence[Span]) -> Q:
    """The rows whose ``starts_at`` to ``ends_at`` shares any time with one of ``windows``."""
    return reduce(or_, (Q(starts_at__lt=window.ends_at, ends_at__gt=window.starts_at) for window in windows))


def _class_activities(area_ids: set[int], windows: Sequence[Span]) -> list[AreaActivity]:
    """Sessions of published classes; demo classes follow the catalog gate."""
    from classes.models import DEMO_SLUG_PREFIX, ClassOffering, ClassSession
    from core.models import SiteConfiguration

    sessions = ClassSession.objects.filter(
        _running_in(windows),
        class_offering__area_id__in=area_ids,
        class_offering__status=ClassOffering.Status.PUBLISHED,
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
            kind=ActivityKind.CLASS,
            owner=Owner(ActivityKind.CLASS, session.class_offering_id),
        )
        for session in sessions
    ]


def _orientation_activities(area_ids: set[int], windows: Sequence[Span], *, held: bool) -> list[AreaActivity]:
    """Uncancelled orientation slots with at least one active booking; ``held`` counts an unpaid one too."""
    from membership.models import OrientationBooking, OrientationSlot

    bookings = OrientationBooking.objects.seat_holding() if held else OrientationBooking.objects.active()
    slots = (
        OrientationSlot.objects.filter(_running_in(windows), orientation_type__area_id__in=area_ids, is_cancelled=False)
        .filter(Exists(bookings.filter(slot=OuterRef("pk"))))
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
            kind=ActivityKind.ORIENTATION,
            owner=Owner(ActivityKind.ORIENTATION, slot.pk),
        )
        for slot in slots
    ]


def proposals_that_hold(events: Sequence[CommunityEvent]) -> set[int]:
    """The pks of the undecided proposals whose proposer was trusted with the room they ask for (#1952).

    The room is the item that reserves the event's whole Location; only where there is none does one sharing its
    floor count, so access to the room next door never holds this one. The proposer is an active member its Who Can
    Reserve setting lets in by role: its managers, or guild staff and approved members. A room open to every member
    trusts nobody in particular, and a proposal skips its length, horizon, limit and payment rules, so there a
    proposal holds nothing, as where no item reserves the Location.
    A fixed number of queries however many proposals, and none without one.
    """
    from membership.models import Equipment, Location, Member

    asked = [
        (event, event.proposer)
        for event in events
        if event.is_undecided and event.proposer is not None and event.proposer.status == Member.Status.ACTIVE
    ]
    if not asked:
        return set()
    floors: dict[int | None, set[int | None]] = {event.area_id: {event.area_id} for event, _proposer in asked}
    links = Location.shares_space_with.through.objects.filter(from_location_id__in=floors)
    for location_id, linked_id in links.values_list("from_location_id", "to_location_id"):
        floors[location_id].add(linked_id)
    everywhere = set().union(*floors.values())
    rooms = list(
        Equipment.objects.filter(reserves_location=True, is_active=True, area_id__in=everywhere).select_related("guild")
    )
    room_at = {room.area_id: room for room in rooms}  # one per Location: uq_equipment_whole_location
    trusting = [room for room in rooms if room.who_can_reserve != Equipment.ReserveAccess.EVERYONE]
    allowed = Equipment.reservable_by_each(trusting, {proposer for _event, proposer in asked})

    def asks_for(event: CommunityEvent) -> set[int]:
        own = room_at.get(event.area_id)
        return {own.pk} if own is not None else {room.pk for room in rooms if room.area_id in floors[event.area_id]}

    return {event.pk for event, proposer in asked if asks_for(event) & allowed[proposer.pk]}


def _event_activities(area_ids: set[int], windows: Sequence[Span], *, held: bool) -> list[AreaActivity]:
    """Published events, and with ``held`` the scheduled ones and proposals too; a series by its own occurrences.

    A series is expanded around each window alone, never across the gap between two. A proposal nobody decided
    yet closes the space only when :func:`proposals_that_hold` says so.
    """
    from membership.models import CommunityEvent

    last = max(window.ends_at for window in windows)
    events = list(
        (CommunityEvent.objects.holding_rooms() if held else CommunityEvent.objects.published())
        .with_skips()
        .exclude(event_type=CommunityEvent.EventType.STUDIO_HOURS)
        .filter(area_id__in=area_ids)
        .filter((Q(rrule="") & _running_in(windows)) | (~Q(rrule="") & Q(starts_at__lt=last)))
        .select_related("submitted_by__member")
    )
    holding = proposals_that_hold(events) if held else set()
    activities: list[AreaActivity] = []
    for event in events:
        # A date running across two windows is one date, hence the set.
        running = {span for window in windows for span in event.room_spans(*window) if window.overlaps(*span)}
        for span in sorted(running):
            activities.append(
                AreaActivity(
                    location_id=event.area_id,  # type: ignore[arg-type]  # filtered non null above
                    title=event.title if event.is_published else UNPUBLISHED_EVENT_TITLE,
                    starts_at=span.starts_at,
                    ends_at=span.ends_at,
                    space_open=event.space_open,
                    space_note=event.space_note,
                    kind=ActivityKind.EVENT,
                    owner=Owner(ActivityKind.EVENT, event.pk),
                    is_only_asked_for=event.is_undecided and event.pk not in holding,
                )
            )
    return activities


def _reservation_activities(area_ids: set[int], windows: Sequence[Span], *, held: bool) -> list[AreaActivity]:
    """Equipment reservations and blocks: confirmed, and with ``held`` the ones awaiting approval or payment.

    The member who reserved is never read. A manager's block (#657) keeps the area busy too, titled "Held" so
    it never reads as a member's booking. A season reservation (#1095) of one bed or machine is left out: a bed
    held for months says nothing about who is there now. One of a whole location does count as holding it.
    """
    from membership.models import EquipmentReservation

    reservations = EquipmentReservation.objects.holding() if held else EquipmentReservation.objects.confirmed()
    counted = Q(is_season=False) | Q(equipment__reserves_location=True) if held else Q(is_season=False)
    rows = reservations.filter(counted, _running_in(windows), equipment__area_id__in=area_ids).select_related(
        "equipment"
    )
    return [
        AreaActivity(
            location_id=row.equipment.area_id,  # type: ignore[arg-type]  # filtered non null above
            title=f"{'Held' if row.is_block or row.is_awaiting_payment else 'Reserved'}: {row.equipment.name}",
            starts_at=row.starts_at,
            ends_at=row.ends_at,
            space_open=row.space_open,
            space_note=row.space_note,
            kind=ActivityKind.RESERVATION if row.equipment.reserves_location else ActivityKind.TOOL,
            owner=Owner(ActivityKind.RESERVATION, row.equipment_id),
            # Nothing about an unpaid hold shows until it is paid, as on the item's own schedule (#749).
            purpose=row.purpose if row.equipment.reserves_location and not row.is_awaiting_payment else "",
            reservation_id=row.pk,
        )
        for row in rows
    ]


def activities_in(area_ids: set[int], windows: Sequence[Span], *, held: bool) -> list[AreaActivity]:
    """Everything using any of ``area_ids`` at some moment of ``windows``, in a fixed number of queries.

    Args:
        area_ids: The locations to read, linked ones included by the caller.
        windows: The stretches asked about, at least one and apart from each other. The caller bounds them:
            a series is expanded over every one.
        held: False reads what is really on, for the guild page's light. True also reads what only holds its
            time so far, or asks for it: a proposal awaiting review, a scheduled event, an unpaid or
            unapproved booking.
    """
    return [
        *_class_activities(area_ids, windows),
        *_orientation_activities(area_ids, windows, held=held),
        *_event_activities(area_ids, windows, held=held),
        *_reservation_activities(area_ids, windows, held=held),
    ]

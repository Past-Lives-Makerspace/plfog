"""Open one kind on every set of a person's hours at once (#1354).

A new set starts with everything ticked; a saved set offers what the person does not give there
yet, unticked, so opening a kind on hours already made took an Edit on each set. :func:`open_all`
does that edit for every set: Every Week, and Available On from today on. Each set is one
:class:`hours.edit.HoursEdit` built from the set as stored plus the kind with its usual settings
(what a new set's block starts with), so it is checked and written exactly as Edit, tick, Done
would. A set that already offers the kind is left alone, a paused row of the kind is ticked back on
with its own settings, and a set the kind cannot go in is skipped with its reason; the rest save.

The caller holds the person's lock (``hours.follow.lock_person``) across the whole run.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from django.utils import timezone

from hours.edit import TOURS, HoursEdit, OrientationOffer, Owner, TourOffer, rule_key
from hours.models import Hours
from membership.models import OrientationAvailability
from tours.models import FacilityTourSettings, day_label

if TYPE_CHECKING:
    from membership.models import Member


@dataclass(frozen=True)
class OpenKind:
    """One kind the person gives, as the Open All Hours To modal lists it: how many sets offer it already."""

    key: str
    label: str
    owner: Owner | None
    offered: int
    total: int

    @property
    def missing(self) -> int:
        """How many sets would open it."""
        return self.total - self.offered


@dataclass
class Opened:
    """What :func:`open_all` did: the sets it opened the kind on, and each it could not, with why."""

    label: str
    opened: int = 0
    skipped: list[tuple[str, str]] = field(default_factory=list)


def sets_of(member: Member) -> list[Hours]:
    """Every set the page lists: Every Week, then Available On from today on, each with its kind rows."""
    from hours.forms import with_kind_rows

    today = timezone.localdate()
    found = with_kind_rows(Hours.objects.filter(member=member)).order_by("date", "weekday", "start_time")
    return [hours for hours in found if hours.date is None or hours.date >= today]


def offers(hours: Hours, key: str) -> bool:
    """Whether ``hours`` is open to the kind ``key`` now (a paused row does not count)."""
    if key == TOURS:
        return any(True for _ in hours.tour_hours.all())
    return any(rule.is_active and rule_key(rule) == key for rule in hours.orientation_rules.all())


def kinds(member: Member, *, gives_tours: bool, owners: list[Owner]) -> list[OpenKind]:
    """Each kind ``member`` gives, in Open To's order, with how many of their sets offer it."""
    sets = sets_of(member)
    found: list[tuple[str, str, Owner | None]] = [(TOURS, "Tours", None)] if gives_tours else []
    found += [(owner.key, owner.label, owner) for owner in owners]
    return [
        OpenKind(key, label, owner, sum(offers(hours, key) for hours in sets), len(sets)) for key, label, owner in found
    ]


def when(hours: Hours) -> str:
    """``Sat, Dec 6, 10:00 AM to 2:00 PM`` or ``Mondays, 11:00 AM to 8:00 PM``: a skipped set, in words."""
    from hours.page import _clock

    day = day_label(hours.date) if hours.date is not None else f"{hours.get_weekday_display()}s"
    return f"{day}, {_clock(hours.start_time)} to {_clock(hours.end_time)}"


def open_all(member: Member, kind: OpenKind, *, defaults: FacilityTourSettings) -> Opened:
    """Open ``kind`` on every set of ``member``'s hours that does not offer it yet, with its usual settings."""
    from membership import orientations

    result = Opened(kind.label)
    touched: dict[str, Owner] = {}
    for hours in sets_of(member):
        if offers(hours, kind.key):
            continue
        edit = _edit(member, hours, kind, defaults)
        problems = edit.problems()
        if problems:
            first = next(
                message for fields in problems.values() for messages in fields.values() for message in messages
            )
            result.skipped.append((when(hours), first))
            continue
        edit.save(generate=False)
        touched.update({owner.key: owner for owner in edit.touched})
        result.opened += 1
    for owner in touched.values():
        orientations.generate_slots(guild=owner.guild, equipment=owner.equipment)
    return result


def _edit(member: Member, hours: Hours, kind: OpenKind, defaults: FacilityTourSettings) -> HoursEdit:
    """``hours`` as stored, plus ``kind``: its paused row ticked back on, or a new row with the usual settings."""
    tour = next(iter(hours.tour_hours.all()), None)
    tours = TourOffer(tour.tour_minutes, tour.seats) if tour is not None else None
    if kind.key == TOURS:
        tours = TourOffer(defaults.default_tour_minutes, defaults.default_seats)
    rules = list(hours.orientation_rules.all())
    paused = next((rule for rule in rules if not rule.is_active and rule_key(rule) == kind.key), None)
    offered = [_as_stored(rule) for rule in rules if rule.is_active or rule is paused]
    if kind.owner is not None and paused is None:
        first = kind.owner.types().first()
        offered.append(
            OrientationOffer(
                owner=kind.owner,
                on=True,
                orientation_type=first,
                seats=first.default_seats if first is not None else 4,
            )
        )
    return HoursEdit(member, hours, hours.key, tours, offered)


def _as_stored(rule: OrientationAvailability) -> OrientationOffer:
    """A saved row ticked on with the settings it has."""
    return OrientationOffer(
        owner=Owner.of(rule),
        on=True,
        rule=rule,
        orientation_type=rule.orientation_type,
        booking_style=rule.booking_style,
        seats=rule.seats,
        slot_minutes=rule.slot_minutes,
        buffer_minutes=rule.buffer_minutes,
        terms=rule.terms,
    )

"""What blocks a person's time, whatever kind of thing they give (#1300, part 2).

One person, one calendar: a time is busy for someone while any of these holds it.

- A tour they guide that holds seats (booked, attended, or a request waiting on them). A tour
  hour nobody booked blocks nothing; the tour itself keeps selling its own seats.
- An orientation slot of theirs that holds seats (a checkout hold, a request, a confirmed one).
  A fixed slot keeps selling its own seats (``except_slot``).
- A session of a class they teach, unless the class is a Draft or Cancelled.
- A time their Google Calendar shows them busy (``tours.CalendarBusySpan``, read only while the
  calendar is connected, its busy times were read, and Google sign in is set up).
- A day off (``hours.DayOff``): every local day from its first to its last, whole.

:func:`busy_holds` reads them for many people over a range in a fixed number of queries, one
:class:`Hold` per row (My Hours draws them, #1300 part 3); :func:`busy_spans` merges those;
:func:`busy_q` is its SQL twin, for a queryset that must drop busy rows (bookable orientation
slots). Both read the same rules; change one, change the other.

Orientations at once (#1681): a person may set how many orientations they run at the same time
(:class:`hours.models.OrientationsAtOnce`, 1 when unset). Their orientation bookings then hold
their time for another orientation only where the seats held at one moment reach that limit:
:func:`is_busy` and open windows read the peak (:func:`orientation_loads`, :func:`crowded`), and
:func:`busy_q` the sum of every overlapping booking, so a list can only hide more than the write
path refuses, never offer less. With the limit at 1 both are the one booking rule above. Tours
keep it whatever the limit: any booked orientation closes the guide's tour time.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, time, timedelta
from typing import Any, NamedTuple, cast

from django.db.models import Count, DateTimeField, Exists, ExpressionWrapper, OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce, TruncDate
from django.db.models.lookups import GreaterThan, GreaterThanOrEqual
from django.utils import timezone

from classes.models import ClassOffering, ClassSession
from hours.models import DayOff, OrientationsAtOnce
from membership.models import OrientationBooking, OrientationSlot
from tours import google
from tours.models import CalendarBusySpan, TourBooking, TourCalendarConnection

Span = tuple[datetime, datetime]

#: A class in one of these states blocks nobody's time.
IDLE_CLASSES = (ClassOffering.Status.DRAFT, ClassOffering.Status.CANCELLED)
#: An orientation booking in one of these holds its slot's seat, and so its orientor's time.
SEAT_HOLDING = (
    OrientationBooking.Status.PENDING_PAYMENT,
    OrientationBooking.Status.REQUESTED,
    OrientationBooking.Status.CONFIRMED,
)


def _midnight(day: date) -> datetime:
    """The aware start of a local day."""
    return timezone.make_aware(datetime.combine(day, time.min))


def _merge(spans: list[Span]) -> list[Span]:
    """Spans sorted, with overlapping and touching ones joined."""
    merged: list[Span] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


class Hold(NamedTuple):
    """One thing holding a person's time, before merging: who, when, what kind and which row.

    ``source`` is one of :data:`SOURCES`; ``ref`` is that row's pk (a tour booking, an orientation
    slot, a class session, a Google busy span or a day off), so a reader can name what it is.
    """

    member_id: int
    starts_at: datetime
    ends_at: datetime
    source: str
    ref: int


TOUR, ORIENTATION, CLASS, GOOGLE, DAY_OFF = "tour", "orientation", "class", "google", "day_off"
#: Every kind of hold, in the order :func:`busy_holds` reads them.
SOURCES = (TOUR, ORIENTATION, CLASS, GOOGLE, DAY_OFF)


def _as_holds(rows: Iterable[tuple[int, datetime, datetime, int]], source: str) -> list[Hold]:
    """``(member, start, end, pk)`` rows as holds of one ``source``."""
    return [Hold(member_id, starts_at, ends_at, source, pk) for member_id, starts_at, ends_at, pk in rows]


def busy_holds(
    member_ids: Iterable[int],
    first: datetime,
    before: datetime,
    *,
    tours: bool = True,
    google_busy: bool = True,
    except_slot: int | None = None,
    orientations: bool = True,
) -> list[Hold]:
    """Everything holding the listed people's time from ``first`` to ``before``, unmerged (My Hours' week, #1300).

    The rows :func:`busy_spans` merges, one per tour booking, seat holding slot (once however many
    seats it holds), class session taught, Google busy span and day off (whole local days). The
    keywords are :func:`busy_spans`'s. At most five queries.
    """
    ids = set(member_ids)
    if not ids:
        return []
    overlap = {"starts_at__lt": before, "ends_at__gt": first}
    holds: list[Hold] = []
    if tours:
        tour_rows = (
            TourBooking.objects.holding_seats()
            .filter(guide_id__in=ids, **overlap)
            .values_list("guide_id", "starts_at", "ends_at", "pk")
        )
        holds += _as_holds(tour_rows, TOUR)
    if orientations:
        slots = OrientationSlot.objects.filter(
            orienter_id__in=ids, is_cancelled=False, bookings__status__in=SEAT_HOLDING, **overlap
        )
        if except_slot is not None:
            slots = slots.exclude(pk=except_slot)
        holds += _as_holds(slots.values_list("orienter_id", "starts_at", "ends_at", "pk").distinct(), ORIENTATION)
    class_rows = (
        ClassSession.objects.filter(class_offering__instructor_rows__member_id__in=ids, **overlap)
        .exclude(class_offering__status__in=IDLE_CLASSES)
        .values_list("class_offering__instructor_rows__member_id", "starts_at", "ends_at", "pk")
    )
    holds += _as_holds(class_rows, CLASS)
    if google_busy and google.is_configured():
        google_rows = CalendarBusySpan.objects.filter(
            connection__guide_id__in=ids,
            connection__status=TourCalendarConnection.Status.CONNECTED,
            connection__busy_checked_at__isnull=False,
            **overlap,
        ).values_list("connection__guide_id", "starts_at", "ends_at", "pk")
        holds += _as_holds(google_rows, GOOGLE)
    days_off = DayOff.objects.filter(
        member_id__in=ids, starts_on__lte=timezone.localdate(before), ends_on__gte=timezone.localdate(first)
    )
    for member_id, starts_on, ends_on, pk in days_off.values_list("member_id", "starts_on", "ends_on", "pk"):
        holds.append(Hold(member_id, _midnight(starts_on), _midnight(ends_on + timedelta(days=1)), DAY_OFF, pk))
    return holds


def busy_spans(
    member_ids: Iterable[int],
    first: datetime,
    before: datetime,
    *,
    tours: bool = True,
    google_busy: bool = True,
    except_slot: int | None = None,
    orientations: bool = True,
) -> dict[int, list[Span]]:
    """Each listed person's busy time overlapping ``first`` to ``before``, merged and in order.

    Args:
        member_ids: whose time.
        first: the range's aware start.
        before: the range's aware end.
        tours: count their booked tours. The tours engine passes False: a guide's own tour keeps
            selling its seats, and another guide's booked tour is its own rule (#1312).
        google_busy: count their Google Calendar's busy times. Staff choosing a time pass False,
            as tours always have (#951).
        except_slot: an orientation slot whose own seats never block it (the slot being booked).
        orientations: count their seat holding orientation slots. Open windows pass False and read
            :func:`orientation_loads` themselves, to apply the person's Orientations at once (#1681).

    Returns:
        A list for every listed person, empty when nothing holds their time. At most five queries
        (:func:`busy_holds`, merged).
    """
    ids = set(member_ids)
    found: dict[int, list[Span]] = {member_id: [] for member_id in ids}
    holds = busy_holds(
        ids, first, before, tours=tours, google_busy=google_busy, except_slot=except_slot, orientations=orientations
    )
    for hold in holds:
        found[hold.member_id].append((hold.starts_at, hold.ends_at))
    return {member_id: _merge(spans) for member_id, spans in found.items()}


class Load(NamedTuple):
    """One orientation slot's seats held over its span: what Orientations at once counts (#1681)."""

    slot: int
    starts_at: datetime
    ends_at: datetime
    seats: int


def orientation_loads(
    member_ids: Iterable[int], first: datetime, before: datetime, *, except_slot: int | None = None
) -> dict[int, list[Load]]:
    """Each listed person's seat holding orientation slots overlapping ``first`` to ``before``, with seats held.

    One :class:`Load` per uncancelled slot holding at least one seat (:data:`SEAT_HOLDING`), any
    guild or tool; ``except_slot`` is left out. A list for every listed person. One query.
    """
    ids = set(member_ids)
    found: dict[int, list[Load]] = {member_id: [] for member_id in ids}
    slots = OrientationSlot.objects.filter(
        orienter_id__in=ids, is_cancelled=False, starts_at__lt=before, ends_at__gt=first
    )
    if except_slot is not None:
        slots = slots.exclude(pk=except_slot)
    rows = (
        slots.annotate(held=Count("bookings", filter=Q(bookings__status__in=SEAT_HOLDING)))
        .filter(held__gt=0)
        .values_list("orienter_id", "pk", "starts_at", "ends_at", "held")
    )
    for member_id, pk, starts_at, ends_at, held in rows:
        found[member_id].append(Load(pk, starts_at, ends_at, held))
    return found


def crowded(loads: Iterable[Load], at_least: int) -> list[Span]:
    """Where the seats held at the same moment reach ``at_least``, merged and in order.

    One slot ending as another starts never overlaps it, so touching ends do not add up: at one
    moment the ends are read before the starts, so no span opens and closes at the same moment.
    """
    edges = sorted(
        [(load.starts_at, 1, load.seats) for load in loads] + [(load.ends_at, 0, -load.seats) for load in loads]
    )
    spans: list[Span] = []
    held = 0
    opened: datetime | None = None
    for moment, _, change in edges:
        held += change
        if held >= at_least and opened is None:
            opened = moment
        elif held < at_least and opened is not None:
            spans.append((opened, moment))
            opened = None
    return _merge(spans)


def is_busy(
    member_id: int,
    starts_at: datetime,
    ends_at: datetime,
    *,
    google_busy: bool = True,
    except_slot: int | None = None,
    own_seats: int = 0,
) -> bool:
    """Whether ``member_id``'s time from ``starts_at`` to ``ends_at`` is held for one more orientation booking.

    Anything in :func:`busy_spans` but orientations holds it. Their other orientation bookings hold
    it where, at one moment, they reach their Orientations at once less ``own_seats`` (the seats the
    slot being booked already holds), and never less than one (#1681): with the limit at 1, any other
    booking does, and a slot alone keeps selling its own seats. Touching ends do not count. The other
    keywords are :func:`busy_spans`'s.
    """
    spans = busy_spans(
        [member_id], starts_at, ends_at, google_busy=google_busy, except_slot=except_slot, orientations=False
    )
    loads = orientation_loads([member_id], starts_at, ends_at, except_slot=except_slot)[member_id]
    limit = OrientationsAtOnce.limits([member_id])[member_id]
    spans[member_id] += crowded(loads, max(limit - own_seats, 1))
    return any(start < ends_at and starts_at < end for start, end in spans[member_id])


def _count(rows: Any, by: str) -> Subquery:
    """A subquery counting ``rows`` (already filtered to one outer row), grouped on ``by`` so it is one value."""
    return Subquery(rows.order_by().values(by).annotate(found=Count("pk")).values("found")[:1])


def busy_q(member: str, starts_at: str, ends_at: str, *, except_slot: str | None = None) -> Q:
    """The SQL twin of :func:`busy_spans` (tours and Google included) for the rows of an outer queryset.

    ``member``, ``starts_at`` and ``ends_at`` name the outer row's fields (an orientation slot's
    ``orienter_id``, ``starts_at``, ``ends_at``); ``except_slot`` names the field holding the slot
    whose own seats never block it. True where the person's time is busy; a row with no person
    (a shared slot) is never busy. A day off is busy from its first local day to its last, so a
    row is caught when it starts on one, or runs into one.

    Other orientation bookings make the row busy when there is at least one and, with the seats
    the row's own slot holds, they reach the person's Orientations at once (#1681). It adds every
    booking overlapping the row, where :func:`is_busy` takes the peak at one moment, so it can only
    hide a time the write path would take, never show one it refuses.
    """
    person, start, end = OuterRef(member), OuterRef(starts_at), OuterRef(ends_at)
    overlap = {"starts_at__lt": end, "ends_at__gt": start}
    held = OrientationBooking.objects.filter(
        status__in=SEAT_HOLDING,
        slot__orienter_id=person,
        slot__is_cancelled=False,
        slot__starts_at__lt=end,
        slot__ends_at__gt=start,
    )
    own: Any = Value(0)
    if except_slot is not None:
        held = held.exclude(slot_id=OuterRef(except_slot))
        own_held = OrientationBooking.objects.filter(status__in=SEAT_HOLDING, slot_id=OuterRef(except_slot))
        own = Coalesce(_count(own_held, "slot_id"), 0)
    others = Coalesce(_count(held, "slot__orienter_id"), 0)
    limit = Coalesce(Subquery(OrientationsAtOnce.objects.filter(member_id=person).values("limit")[:1]), 1)
    orientations = Q(GreaterThan(others, 0)) & Q(GreaterThanOrEqual(others + own, limit))
    first_instant = ExpressionWrapper(start, output_field=DateTimeField())
    last_instant = ExpressionWrapper(end - timedelta(microseconds=1), output_field=DateTimeField())
    # ``Exists | Exists`` is a Q at runtime; django-stubs widens the chain to Combinable.
    found = cast(
        Q,
        Exists(TourBooking.objects.holding_seats().filter(guide_id=person, **overlap))
        | orientations
        | Exists(
            ClassSession.objects.filter(class_offering__instructor_rows__member_id=person, **overlap).exclude(
                class_offering__status__in=IDLE_CLASSES
            )
        )
        | Exists(
            DayOff.objects.filter(
                member_id=person, starts_on__lte=TruncDate(last_instant), ends_on__gte=TruncDate(first_instant)
            )
        ),
    )
    if google.is_configured():
        found = cast(
            Q,
            found
            | Exists(
                CalendarBusySpan.objects.filter(
                    connection__guide_id=person,
                    connection__status=TourCalendarConnection.Status.CONNECTED,
                    connection__busy_checked_at__isnull=False,
                    **overlap,
                )
            ),
        )
    return found

"""The three cards under the tiles of Home's Guild Officers tab (#1514, part 2): Upcoming, Needs Attention, New Guild Members.

Each shows for every guild on the switcher (Felix, 2026-12-07): a guild the viewer only belongs to gets the same three
cards as one they lead. The one gate inside them is Needs Attention's Review button.

- **Upcoming** is My Home's Upcoming (``hub.home``) for one guild instead of one member: the guild's published community
  events at their next occurrence, its class sessions (the ``source="classes"`` calendar rows filed under it), its
  bookable orientation slots, and its regular meeting (``Guild.next_meeting_occurrence``, when that is not an event the
  first source already lists); soonest first, the next :data:`UPCOMING_HORIZON_DAYS` days, at most
  :data:`UPCOMING_LIMIT`. Each is an ``UpcomingItem`` drawn by ``_home_upcoming_row.html``, with a seat line ("6 of 8
  signed up", "2 of 4 seats taken") a member's own Home has no use for.
- **Needs Attention** is what waits on the guild's officers: its orientation requests waiting
  (``OrientationBooking.objects.pending`` on the guild's own types and its equipment's, soonest first), each a
  ``WaitingRequest`` worded as My Home's Guild Activity words it, and its classes with an undecided guild lead gate (a
  PENDING class filed under the guild whose ``GUILD_LEAD`` approval has no decision). Review opens the gate's review
  page for a viewer in ``Guild.class_reviewers`` or an admin by the effective role; anyone else reads the line alone.
- **New Guild Members** is the period's joins by ``joined_at``, newest first, at most :data:`NEW_MEMBERS_LIMIT`, each
  with whether the member has signed in (their account's last sign in is set).

A fixed number of queries whatever the rows: one per Upcoming source (two for the classes with their seats, three for
the meeting), three for the requests, two for the reviews, one for the joins. Download CSV (part 3) builds the same
cards with Upcoming's and New Guild Members' caps lifted (``for_csv``), as the Admin tab's CSV carries every row.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

from django.db.models import Count, Q
from django.urls import reverse
from django.utils import timezone

from core.models import EventDelivery
from hq.access import renders_as_admin, viewer_member
from hub.home import (
    UPCOMING_HORIZON_DAYS,
    UpcomingItem,
    _event_kind,
    _event_place,
    _local_class_session_pk,
    _next_occurrence,
)
from membership.models import CalendarEvent, CommunityEvent, Guild, Member, OrientationBooking, OrientationSlot
from membership.orientations import WaitingRequest

if TYPE_CHECKING:
    from datetime import date, datetime

    from django.http import HttpRequest

    from classes.models import ClassOffering
    from hub.growth import DateRange

#: How many rows Upcoming shows: the soonest six in the next 90 days.
UPCOMING_LIMIT = 6
#: How many joins New Guild Members lists; the tile counts them all.
NEW_MEMBERS_LIMIT = 8


@dataclass(frozen=True)
class ClassReview:
    """A class awaiting the guild lead's decision: when it was submitted, who teaches it, and the review page for a viewer who may decide."""

    offering: ClassOffering
    submitted: datetime
    instructors: str
    review_url: str = ""


@dataclass(frozen=True)
class NewGuildMember:
    """One member who joined the guild in the period, and whether they have signed in yet."""

    name: str
    joined: datetime
    signed_in: bool


@dataclass(frozen=True)
class GuildCards:
    """What the three cards draw for one guild and one period."""

    upcoming: list[UpcomingItem]
    requests: list[WaitingRequest]
    reviews: list[ClassReview]
    new_members: list[NewGuildMember]
    #: The period's joins in all (the New guild members tile's count) and the guild's members in all.
    joined_total: int
    member_total: int

    @property
    def waits(self) -> bool:
        """Whether Needs Attention has a row."""
        return bool(self.requests or self.reviews)


def _seat_line(taken: int, seats: int, words: str) -> str:
    """ "2 of 4 seats taken", "6 of 8 signed up"; nothing for a thing with no seats to count."""
    return f"{taken} of {seats} {words}" if seats else ""


# ---------------------------------------------------------------------------
# Upcoming
# ---------------------------------------------------------------------------


def _event_items(guild: Guild, today: date, horizon: date, now: datetime) -> list[UpcomingItem]:
    """The guild's published events, each at its next occurrence in the window. One query."""
    items: list[UpcomingItem] = []
    events = CommunityEvent.objects.published().upcoming().for_guild(guild).with_skips().select_related("guild", "area")
    for event in events:
        occurrence = _next_occurrence(event, today, horizon, now)
        if occurrence is None:
            continue
        duration = event.ends_at - event.starts_at
        items.append(
            UpcomingItem(
                title=event.title,
                start=occurrence,
                end=occurrence + duration,
                kind=_event_kind(event),
                url=f"{reverse('hub_event_detail', args=[event.pk])}{event.date_query(occurrence)}",
                location=_event_place(event),
                video_url=event.video_url,
            )
        )
    return items


def _class_seats(rows: list[CalendarEvent]) -> dict[int | None, str]:
    """Each row's "6 of 8 signed up" by the session behind it: one aggregate over the classes, never a count per row."""
    from classes.models import CAPACITY_CONSUMING_REGISTRATION_STATUSES, ClassSession

    pks = [pk for pk in (_local_class_session_pk(row.uid) for row in rows) if pk is not None]
    if not pks:
        return {}
    taken = Count(
        "class_offering__registrations",
        filter=Q(class_offering__registrations__status__in=CAPACITY_CONSUMING_REGISTRATION_STATUSES),
    )
    sessions = ClassSession.objects.filter(pk__in=pks).annotate(taken=taken)
    return {
        pk: _seat_line(count, capacity, "signed up")
        for pk, count, capacity in sessions.values_list("pk", "taken", "class_offering__capacity")
    }


def _class_items(guild: Guild, horizon: date, limit: int | None) -> list[UpcomingItem]:
    """The guild's class sessions on the calendar (the ``source="classes"`` rows filed under it) with their seat lines. Two queries."""
    rows = list(
        CalendarEvent.objects.upcoming()
        .filter(source=CalendarEvent.Source.CLASSES, guild=guild, start_dt__date__lte=horizon)
        .order_by("start_dt")[:limit]
    )
    seats = _class_seats(rows)
    calendar_url = reverse("hub_community_calendar")
    return [
        UpcomingItem(
            title=row.title,
            start=row.start_dt,
            end=row.end_dt,
            kind="Class",
            url=row.url or calendar_url,
            location=row.location,
            # A row from anywhere but the class sync names no session, and its item simply has no seat line.
            seats=seats.get(_local_class_session_pk(row.uid), ""),
        )
        for row in rows
    ]


def _slot_items(guild: Guild, horizon: date, limit: int | None) -> list[UpcomingItem]:
    """The guild's bookable orientation slots in the window, each with its seats taken. One query."""
    page = reverse("hub_guild_detail", args=[guild.slug])
    slots = (
        OrientationSlot.objects.bookable()
        .for_guild(guild)
        .filter(starts_at__date__lte=horizon)
        .with_seat_holding_count()
        .select_related("orientation_type")
        .order_by("starts_at")[:limit]
    )
    return [
        UpcomingItem(
            title=f"{slot.orientation_type.name} orientation",
            start=slot.starts_at,
            end=slot.ends_at,
            kind="Orientation",
            url=f"{page}?tab=orientations",
            location=slot.location,
            seats=_seat_line(slot.seats_taken, slot.seats, "seats taken"),
        )
        for slot in slots
    ]


def _meeting_item(guild: Guild, horizon: date) -> UpcomingItem | None:
    """The guild's regular meeting at its next date, from its cadence or a scheduled Meeting row. Three queries.

    A meeting that is one of the guild's own events carries the event's title and is already listed by
    :func:`_event_items`, so it is left out here.
    """
    meeting = guild.next_meeting_occurrence(meetings_only=True)
    if meeting is None or meeting.title or timezone.localdate(meeting.when) > horizon:
        return None
    page = reverse("hub_guild_detail", args=[guild.slug])
    return UpcomingItem(
        title=f"{guild.name} Meeting",
        start=meeting.when,
        end=meeting.when,
        kind="Meeting",
        url=f"{page}?tab=meetings",
        location=meeting.location,
    )


def upcoming_items(guild: Guild, now: datetime, limit: int | None = UPCOMING_LIMIT) -> list[UpcomingItem]:
    """The guild's next items in the window, every source merged soonest first and capped at ``limit`` (None for all), as My Home merges them."""
    today = timezone.localdate(now)
    horizon = today + timedelta(days=UPCOMING_HORIZON_DAYS)
    items = (
        _event_items(guild, today, horizon, now)
        + _class_items(guild, horizon, limit)
        + _slot_items(guild, horizon, limit)
    )
    meeting = _meeting_item(guild, horizon)
    if meeting is not None:
        items.append(meeting)
    items.sort(key=lambda item: item.start)
    return items[:limit]


# ---------------------------------------------------------------------------
# Needs Attention
# ---------------------------------------------------------------------------


def waiting_requests(guild: Guild, now: datetime) -> list[WaitingRequest]:
    """The guild's orientation requests waiting on a reply, soonest first, each with who it was sent to. Three queries.

    The requests are the pending bookings on the guild's own orientation types and on its equipment's; who was told is
    read from the delivery ledger the way ``membership.orientations.home_orientation_requests`` reads it for a member,
    so the tip under each row is the one My Home's Guild Activity shows.
    """
    bookings = list(
        OrientationBooking.objects.pending(now)
        .filter(Q(orientation_type__guild=guild) | Q(orientation_type__equipment__guild=guild))
        .select_related("member", "slot", "orientation_type")
        .order_by("slot__starts_at", "pk")
    )
    if not bookings:
        return []
    periods = {booking.pk: f"booking:{booking.pk}:request" for booking in bookings}
    sent: dict[str, set[int]] = defaultdict(set)
    deliveries = EventDelivery.objects.filter(
        event_key="orientation_requested", period__in=list(periods.values()), target_ref__startswith="user:"
    )
    for period, target_ref in deliveries.values_list("period", "target_ref"):
        sent[period].add(int(target_ref.removeprefix("user:")))
    user_ids = set[int]().union(*sent.values())
    names = {person.user_id: person.staff_label for person in Member.objects.filter(user_id__in=user_ids)}
    return [
        WaitingRequest(
            booking=booking,
            notified=tuple(sorted(names[user_id] for user_id in sent[periods[booking.pk]] if user_id in names)),
            now=now,
        )
        for booking in bookings
    ]


def class_reviews(guild: Guild, *, may_review: bool) -> list[ClassReview]:
    """The guild's classes with an undecided guild lead gate, the longest waiting first; Review only for a viewer who may decide. Two queries."""
    from classes.models import ClassApproval, ClassOffering

    gates = (
        ClassApproval.objects.pending()
        .filter(
            role=ClassApproval.Role.GUILD_LEAD,
            class_offering__status=ClassOffering.Status.PENDING,
            class_offering__category__guild=guild,
        )
        .select_related("class_offering")
        .prefetch_related("class_offering__instructor_rows")
        .order_by("created_at", "pk")
    )
    return [
        ClassReview(
            offering=gate.class_offering,
            submitted=gate.created_at,
            instructors=gate.class_offering.staff_instructor_names,
            review_url=gate.review_path if may_review else "",
        )
        for gate in gates
    ]


def may_review_classes(request: HttpRequest, guild: Guild) -> bool:
    """Whether the viewer gets Review: an admin by the effective role, or a member in ``Guild.class_reviewers``. At most one query."""
    if renders_as_admin(request):
        return True
    member = viewer_member(request)
    return member is not None and guild.reviews_classes(member)


# ---------------------------------------------------------------------------
# New Guild Members
# ---------------------------------------------------------------------------


def new_guild_members(guild: Guild, rng: DateRange, limit: int | None = NEW_MEMBERS_LIMIT) -> list[NewGuildMember]:
    """The period's joins, newest first, at most ``limit`` (None for all), each with whether they have signed in. One query."""
    rows = (
        guild.memberships.filter(rng.q("joined_at"))
        .select_related("member__user")
        .order_by("-joined_at", "-pk")[:limit]
    )
    return [
        NewGuildMember(
            name=row.member.staff_label,
            joined=row.joined_at,
            signed_in=row.member.user is not None and row.member.user.last_login is not None,
        )
        for row in rows
    ]


# ---------------------------------------------------------------------------
# The three cards
# ---------------------------------------------------------------------------


def guild_cards(
    request: HttpRequest,
    guild: Guild,
    rng: DateRange,
    now: datetime,
    *,
    joined_total: int,
    member_total: int,
    for_csv: bool = False,
) -> GuildCards:
    """Build the three cards for one guild and one period; the totals come from the New guild members tile.

    ``for_csv`` lifts Upcoming's and New Guild Members' caps: the CSV carries every row (part 3).
    """
    return GuildCards(
        upcoming=upcoming_items(guild, now, None if for_csv else UPCOMING_LIMIT),
        requests=waiting_requests(guild, now),
        reviews=class_reviews(guild, may_review=may_review_classes(request, guild)),
        new_members=new_guild_members(guild, rng, None if for_csv else NEW_MEMBERS_LIMIT),
        joined_total=joined_total,
        member_total=member_total,
    )

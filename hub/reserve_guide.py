"""The guide, "Reserve or Create an Event" (#1952, part 3): what it offers somebody, and which save each answer takes.

It is a front door, never a second way in. An event is made by the form and the save of the page that person
would have used (:class:`EventRoad`); a reservation by ``block_time`` for whoever manages the room and
``reserve`` for everyone else; anything that needs more than a time (an orientation, an agreement, a payment,
an approval) opens the item's own page. Every list here is asked of the request, so a View As preview sees what
that person would, and every save is refused again by the service it calls.

The page is ``hub/reserve_views.py`` and ``templates/hub/reserve_guide.html``, its steps
``static/js/reserve_guide.js``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from functools import cached_property
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlencode

from django.db.models import TextChoices
from django.http import HttpRequest
from django.urls import reverse
from django.utils import timezone

from core.features import features_for
from core.models import SiteConfiguration
from hub.equipment_views import _clock_label, _day_timeline, _equipment_queryset, reservation_cards
from hub.forms import CommunityEventForm, EventRoomForm, RoomReservationForm
from hub.views import (
    _event_composer_kwargs,
    _get_member,
    _may_open_an_event_form,
    proposal_form_kwargs,
    save_calendar_event,
    save_guild_event,
    save_proposal,
)
from membership import equipment as equipment_service
from membership.models import CommunityEvent, Equipment, EquipmentError, EquipmentReservation, Guild, Location, Member
from membership.permissions import (
    EventCreateMode,
    can_administer_events,
    can_edit_guild,
    can_manage_equipment,
    editable_meeting_scopes,
    event_create_mode,
    manageable_equipment_ids,
    reservable_equipment_ids,
)
from membership.services.location_activity import ActivityKind, Owner, Span, proposals_that_hold
from membership.services.room_clashes import ROOM_FREE, ROOM_HORIZON, RoomCheck, check_room

if TYPE_CHECKING:
    from django.contrib.auth.models import User
    from django.db.models import QuerySet

#: The guide's steps, by number: what ``data-composer-step`` and the step bar carry.
START, WHERE, DETAILS, REVIEW = 1, 2, 3, 4

#: The event form's fields that sit on the first two steps; every other one is on Event Details.
_START_FIELDS = frozenset({"google_calendar_target"})
_WHERE_FIELDS = frozenset({"area", "starts_at", "ends_at", "space_open", "space_note"})


class What(TextChoices):
    """The Start step's answers."""

    ROOM = "room", "Reserve a room or space"
    TOOL = "tool", "Reserve a tool"
    EVENT = "event", "Create an event"


#: The line under each answer.
WHAT_HINTS = {
    What.ROOM: "Hold it for your guild or yourself. Members are not notified.",
    What.TOOL: "Pick the tool, then a time on its schedule.",
    What.EVENT: "Pick a room and time, add the details, and announce it.",
}

#: Where Cancel goes, by the ``from`` a page's button carries: a closed list, so no address is ever read from the URL.
_ORIGINS: dict[str, str] = {"reservations": "hub_equipment_index", "manage-events": "hub_admin_events"}


def guide_url(what: str = "", *, guild: Guild | None = None, origin: str = "") -> str:
    """The guide's address with what the page linking to it already knows."""
    known = {"what": what, "guild": str(guild.pk) if guild is not None else "", "from": origin}
    query = urlencode({key: value for key, value in known.items() if value})
    return reverse("hub_reserve") + (f"?{query}" if query else "")


# --- Reserving ---------------------------------------------------------------


def _reservable(request: HttpRequest) -> list[Equipment]:
    """The active items this request may reserve; none while Reservations is off or for anyone not an active member."""
    member = _get_member(request)
    if member is None or member.status != Member.Status.ACTIVE or not request.view_as.is_member:  # type: ignore[attr-defined]
        return []
    if not features_for(request)["equipment"].is_on:
        return []
    items = list(Equipment.objects.active().select_related("guild").order_by("name"))
    allowed = reservable_equipment_ids(request, items)
    return [item for item in items if item.pk in allowed]


def reservable_rooms(request: HttpRequest, *, guild: Guild | None = None) -> list[Equipment]:
    """The rooms and spaces this request may reserve, or only ``guild``'s."""
    rooms = [item for item in _reservable(request) if item.kind != Equipment.Kind.TOOL]
    return rooms if guild is None else [room for room in rooms if room.guild_id == guild.pk]


def shows_button(request: HttpRequest) -> bool:
    """Whether a page offers the guide: to whoever may create an event or reserve a room.

    Someone who could only pick a tool in it is left out: every tool is already on the Reservations page.
    """
    return _may_open_an_event_form(request) or bool(reservable_rooms(request))


def shows_guild_button(request: HttpRequest, guild: Guild) -> bool:
    """Whether ``guild``'s page offers the guide: to whoever edits the guild or may reserve one of its rooms."""
    return can_edit_guild(request, guild) or bool(reservable_rooms(request, guild=guild))


@dataclass(frozen=True)
class GuideItem:
    """One item on the Where and When step, and how this person books it."""

    equipment: Equipment
    #: They manage it, so the guide holds the time for them.
    manages: bool
    #: It needs more than a time, so the step opens the item's own page.
    opens_own_page: bool

    @property
    def is_tool(self) -> bool:
        return self.equipment.kind == Equipment.Kind.TOOL

    def page_url(self, day: date | None = None) -> str:
        """The item's own page, on ``day`` when one is picked."""
        page = reverse("hub_equipment_detail", args=[self.equipment.slug])
        return f"{page}?day={day.isoformat()}" if day is not None else page

    def problem(self, member: Member, starts_at: datetime, ends_at: datetime) -> str:
        """Why the booking service would refuse this time right now, or ""; the save asks it again under its lock."""
        try:
            if self.manages:
                self.equipment.ensure_blockable(member, starts_at, ends_at)
            else:
                self.equipment.ensure_reservable(member, starts_at, _minutes(starts_at, ends_at))
        except EquipmentError as exc:
            return str(exc)
        return ""

    def book(self, member: Member, form: RoomReservationForm) -> EquipmentReservation:
        """Hold the time for a manager, or reserve it like anyone else; nothing is announced either way.

        Raises:
            EquipmentError: With the service's own message, when it may not be booked. Nothing was saved.
        """
        starts_at, ends_at = form.cleaned_data["starts_at"], form.cleaned_data["ends_at"]
        purpose = form.cleaned_data["purpose"]
        if self.manages:
            return equipment_service.block_time(
                self.equipment, member, starts_at, ends_at, reason=purpose, space=form.space()
            )
        return equipment_service.reserve(
            self.equipment, member, starts_at, _minutes(starts_at, ends_at), purpose=purpose, space=form.space()
        )


def _minutes(starts_at: datetime, ends_at: datetime) -> int:
    """The length as the clock on the wall counts it, which is how ``reserve`` adds it back on."""
    return int((ends_at - starts_at).total_seconds() // 60)


# --- Creating an event -------------------------------------------------------


@dataclass(frozen=True)
class EventRoad:
    """How this person's new event is made: the form and the save of the page they would have used before the guide."""

    form_kwargs: dict[str, Any]
    save: Callable[[HttpRequest, CommunityEventForm], bool]
    done_url: Callable[[CommunityEvent], str]
    #: The guild the event is for, when the page that opened the guide settled it.
    guild: Guild | None = None
    #: Guild staff who add events to their guilds alone, and have more than one: the guild must be picked.
    must_pick_guild: bool = False
    #: It goes to the site's member event policy rather than straight out.
    is_proposal: bool = False
    #: A proposal that goes live at once (the open policy), so nothing calls it a submission.
    publishes_proposal: bool = False
    initial: dict[str, Any] = field(default_factory=dict)

    def form(self, event: CommunityEvent, *args: Any) -> CommunityEventForm:
        """The event form as this road asks it for the new ``event`` (:meth:`Guide.new_event`), holding a post if given."""
        form = CommunityEventForm(*args, instance=event, initial=self.initial, **self.form_kwargs)
        # What a Location means here: blank is a real answer, said in words.
        form.fields["area"].empty_label = "Somewhere Else"  # type: ignore[attr-defined]  # a ModelChoiceField
        form.fields["space_open"].help_text = RoomReservationForm.SPACE_HINT
        if "google_calendar_target" in form.fields:
            form.fields["google_calendar_target"].label = "Who is it for?"
        if self.must_pick_guild:
            form.fields["guild"].required = True
            form.fields["guild"].empty_label = "Pick a guild"  # type: ignore[attr-defined]
            form.fields["guild"].error_messages["required"] = "Pick the guild this event is for."
        return form


def _calendar_events_url(event: CommunityEvent) -> str:
    return reverse("hub_community_calendar") + "?tab=events"


def _guild_events_url(event: CommunityEvent) -> str:
    return f"{reverse('hub_guild_edit', args=[event.guild_id])}?tab=events"


def _guild_road(request: HttpRequest, guild: Guild) -> EventRoad:
    """Guild Settings' event form for somebody who edits ``guild``, the guild settled."""
    return EventRoad(
        guild=guild,
        form_kwargs={
            "guild": guild,
            "can_choose_audience": editable_meeting_scopes(request)[1],
            "can_publish_quietly": can_administer_events(request),
        },
        save=lambda request, form: save_guild_event(request, guild, form, is_new=True),
        done_url=_guild_events_url,
    )


def _a_staffed_guild_road(request: HttpRequest, guilds: list[Guild]) -> EventRoad:
    """The same form for somebody on the staff of several guilds who came from no guild's page: they pick one of theirs."""
    return EventRoad(
        must_pick_guild=True,
        form_kwargs={
            "guild_choices": Guild.objects.filter(pk__in=[guild.pk for guild in guilds]).order_by("name"),
            "can_choose_audience": True,
            "can_publish_quietly": can_administer_events(request),
        },
        save=lambda request, form: save_guild_event(request, form.cleaned_data["guild"], form, is_new=True),
        done_url=_guild_events_url,
    )


def event_road(request: HttpRequest, guild: Guild | None) -> EventRoad | None:
    """How this request's new event is made, or None when it may make none.

    In the order the old buttons stood: a guild's own form when the guide was opened from a guild they edit;
    the Calendar's for an administrator or a "Can create events" holder; a proposal while the site takes them;
    and last a guild's own form for its staff. ``guild`` is only a starting pick on a form that asks for one,
    so naming a guild in the address gives nobody anything.
    """
    if guild is not None and can_edit_guild(request, guild):
        return _guild_road(request, guild)
    initial = {"guild": guild.pk} if guild is not None else {}
    mode = event_create_mode(request)
    if mode is not None:
        return EventRoad(
            form_kwargs=_event_composer_kwargs(request, CommunityEvent(), review_first=mode == EventCreateMode.REVIEW),
            save=lambda request, form: save_calendar_event(request, form, is_new=True),
            done_url=_calendar_events_url,
            initial=initial,
        )
    policy = SiteConfiguration.load().member_event_policy
    if policy != SiteConfiguration.MemberEventPolicy.DISABLED:
        return EventRoad(
            form_kwargs=proposal_form_kwargs(request, CommunityEvent()),
            save=lambda request, form: save_proposal(request, form, policy=policy, editing=False),
            done_url=_calendar_events_url,
            is_proposal=True,
            publishes_proposal=policy == SiteConfiguration.MemberEventPolicy.OPEN,
            initial=initial,
        )
    staffed, _ = editable_meeting_scopes(request)
    if not staffed:
        return None
    return _guild_road(request, staffed[0]) if len(staffed) == 1 else _a_staffed_guild_road(request, staffed)


# --- The Where and When step -------------------------------------------------


@dataclass(frozen=True)
class DayRow:
    """One line of a location's day."""

    starts_at: datetime
    ends_at: datetime
    label: str
    is_free: bool = False

    @property
    def when(self) -> str:
        return f"{_clock_label(self.starts_at)} to {_clock_label(self.ends_at)}"


@dataclass(frozen=True)
class DayPanel:
    """What the step says about the place picked: its day, and whether the time picked is free."""

    place: str = ""
    day: date | None = None
    rows: tuple[DayRow, ...] = ()
    check: RoomCheck = ROOM_FREE
    #: The booking service's own refusal (its hours, its limits, a time already past), when nothing else refuses.
    problem: str = ""
    #: An item answers for the place, so an empty day means it is not open.
    has_hours: bool = False

    @property
    def empty_line(self) -> str:
        """What a day with nothing on it says: a room that is shut says so, a location with no hours has nothing there."""
        return "No open hours this day." if self.has_hours else "Nothing else is there this day."

    @property
    def refuses(self) -> bool:
        return self.check.refuses or bool(self.problem)


def _busy_label(segment: dict[str, Any]) -> str:
    """A taken stretch of an item's own schedule in the words that schedule uses."""
    reservation = segment["reservation"]
    if segment["label"] or reservation is None:
        return str(segment["label"])
    if segment["held"]:
        return "Held"
    about = "Awaiting approval" if segment["pending"] else reservation.purpose
    return f"{reservation.member.display_name} · {about}" if about else str(reservation.member.display_name)


def _day_rows(item: Equipment | None, area: Location | None, day: date) -> tuple[DayRow, ...]:
    """The day's lines, soonest first: open hours from the item, and what is there from part 2's one reader.

    A Location no item reserves has no hours, so it lists only what is there. A bed or a shared space has no
    Location of its own to read, so its own schedule answers for it.
    """
    timeline = _day_timeline(item, day) if item is not None else []
    rows = [DayRow(seg["starts_at"], seg["ends_at"], "Open", is_free=True) for seg in timeline if seg["is_free"]]
    if area is None:
        rows += [DayRow(seg["starts_at"], seg["ends_at"], _busy_label(seg)) for seg in timeline if not seg["is_free"]]
    else:
        midnight = timezone.make_aware(datetime.combine(day, time.min))
        next_midnight = timezone.make_aware(datetime.combine(day + timedelta(days=1), time.min))
        anyone = Owner(ActivityKind.EVENT, 0)
        uses = check_room(area.pk, [Span.of(midnight, next_midnight)], owner=anyone, names_all=True)
        rows += [
            DayRow(
                max(use.activity.starts_at, midnight),
                min(use.activity.ends_at, next_midnight),
                f"{use.name} · {use.what}",
            )
            for use in (*uses.taken, *uses.shared)
        ]
    return tuple(sorted(rows, key=lambda row: (row.starts_at, row.ends_at)))


def shown_day(raw: str) -> date | None:
    """The day picked, when it is one a schedule is drawn for: today up to the last day part 2 checks."""
    try:
        day = date.fromisoformat(raw)
    except ValueError:
        return None
    today = timezone.localdate()
    return day if today <= day <= today + ROOM_HORIZON else None


class Guide:
    """One request's guide: what it may do, what it already knows, and the pieces each step needs."""

    def __init__(self, request: HttpRequest) -> None:
        self.request = request
        self.member = _get_member(request)

    @cached_property
    def guild(self) -> Guild | None:
        """The guild whose page opened the guide, when the address names one."""
        raw = self.request.GET.get("guild", "")
        return Guild.objects.filter(pk=int(raw)).first() if raw.isdecimal() and len(raw) < 10 else None

    @cached_property
    def road(self) -> EventRoad | None:
        return event_road(self.request, self.guild)

    @cached_property
    def items(self) -> list[GuideItem]:
        """Every item this person may reserve, read in a fixed number of queries however many there are."""
        pks = [item.pk for item in _reservable(self.request)]
        if not pks:
            return []
        cards = reservation_cards(
            self.member, _equipment_queryset().filter(pk__in=pks).order_by("name"), request=self.request
        )
        managed = manageable_equipment_ids(self.request, [card["equipment"] for card in cards])
        return [
            GuideItem(
                equipment=card["equipment"],
                manages=card["equipment"].pk in managed,
                opens_own_page=card["equipment"].pk not in managed
                and not card["equipment"].books_by_time_alone(card["access_state"]),
            )
            for card in cards
        ]

    @property
    def rooms(self) -> list[GuideItem]:
        return [item for item in self.items if not item.is_tool]

    @property
    def tools(self) -> list[GuideItem]:
        """A tool always opens its own page, whoever asks."""
        return [item for item in self.items if item.is_tool]

    # --- Make It an Event (#1952, part 4) ---

    @property
    def names_a_booking(self) -> bool:
        """Whether Make It an Event opened the guide (``?reservation=``), so an event is all it makes."""
        return "reservation" in self.request.GET

    @cached_property
    def booking(self) -> EquipmentReservation | None:
        """The reservation or hold the address names, when this person holds it or manages its item."""
        raw = self.request.GET.get("reservation", "")
        if (
            self.member is None
            or not (raw.isdecimal() and len(raw) < 10)
            or not features_for(self.request)["equipment"].is_on
        ):
            return None
        booking = (
            EquipmentReservation.objects.select_related("equipment__guild", "equipment__area").filter(pk=raw).first()
        )
        if booking is None:
            return None
        is_theirs = booking.member_id == self.member.pk or can_manage_equipment(self.request, booking.equipment)
        return booking if is_theirs else None

    @property
    def _manages_booking(self) -> bool:
        return self.booking is not None and can_manage_equipment(self.request, self.booking.equipment)

    def event_made(self) -> CommunityEvent | None:
        """The event that booking already became, or waits to become; asked afresh each time."""
        return None if self.booking is None else CommunityEvent.objects.filter(replaces=self.booking).first()

    @cached_property
    def converts(self) -> EquipmentReservation | None:
        """The booking the event will take the place of, while it still can."""
        booking = self.booking
        return booking if booking is not None and booking.can_become_event and self.event_made() is None else None

    def new_event(self) -> CommunityEvent:
        """The unsaved event the guide fills in, from the booking it takes the place of when there is one."""
        # Closed until they open it: whoever reserves a room here means to have it, for an event as for a hold.
        event = CommunityEvent(space_open=False)
        if self.converts is not None:
            # ``booking`` asked the request who manages the room, which also counts a superuser without the Admin role.
            event.take_over(self.converts, by=cast(Member, self.member), manages=self._manages_booking)
        return event

    def locations_held_while_waiting(self) -> list[int]:
        """The Locations a proposal from this person keeps others out of while it waits, for what Review says."""
        by = cast("User", self.request.user)
        waiting = CommunityEvent.ModerationState.PENDING
        return sorted(
            proposals_that_hold(
                [
                    CommunityEvent(pk=pk, area_id=pk, moderation_state=waiting, submitted_by=by)
                    for pk in Location.objects.offered().values_list("pk", flat=True)
                ]
            )
        )

    @property
    def choices(self) -> list[tuple[str, str, str]]:
        """What Start offers, as (value, label, hint): only what this person may do."""
        offered = {
            What.ROOM: not self.names_a_booking and bool(self.rooms),
            What.TOOL: not self.names_a_booking and bool(self.tools),
            What.EVENT: self.road is not None,
        }
        return [(what.value, what.label, WHAT_HINTS[what]) for what in What if offered[what]]

    def asked(self, raw: str) -> str:
        """``raw`` when it is something offered here, the only thing offered, or "" for nothing picked yet."""
        values = [value for value, _label, _hint in self.choices]
        if raw in values:
            return raw
        return values[0] if len(values) == 1 else ""

    def room_queryset(self) -> QuerySet[Equipment]:
        """The rooms a reservation may name."""
        return Equipment.objects.filter(pk__in=[room.equipment.pk for room in self.rooms]).order_by("name")

    def item(self, raw: str, *, tool: bool = False) -> GuideItem | None:
        """The room or tool a request names, when it is one this person may reserve."""
        return next((item for item in (self.tools if tool else self.rooms) if str(item.equipment.pk) == raw), None)

    @property
    def starting_room(self) -> int | None:
        """The room to open on: the only one there is, or the only one of the guild that opened the guide."""
        own = [room for room in self.rooms if self.guild is not None and room.equipment.guild_id == self.guild.pk]
        only = own or self.rooms
        return only[0].equipment.pk if len(only) == 1 else None

    @property
    def cancel_url(self) -> str:
        """Where Cancel and Back go: the page that opened the guide, or the Calendar."""
        if self.booking is not None:
            return GuideItem(self.booking.equipment, False, False).page_url(timezone.localdate(self.booking.starts_at))
        origin = self.request.GET.get("from", "")
        if self.guild is not None and origin == "guild-page":
            return reverse("hub_guild_detail", args=[self.guild.slug])
        if self.guild is not None and can_edit_guild(self.request, self.guild):
            return f"{reverse('hub_guild_edit', args=[self.guild.pk])}?tab=events"
        return reverse(_ORIGINS.get(origin, "hub_community_calendar"))

    def day_panel(self, data: Any) -> DayPanel:
        """The step's answer for what is being typed in ``data`` (a GET from the page, or a refused post). Writes nothing."""
        day = shown_day(str(data.get("starts_at", ""))[:10])
        if data.get("what") == What.EVENT:
            return self._event_panel(data, day)
        room = self.item(str(data.get("item", "")))
        return DayPanel() if room is None else self._room_panel(room, data, day)

    def _event_panel(self, data: Any, day: date | None) -> DayPanel:
        raw = str(data.get("area", ""))
        area = Location.objects.offered().filter(pk=int(raw)).first() if raw.isdecimal() and len(raw) < 10 else None
        if area is None or self.road is None:
            return DayPanel()
        item = area.equipment.active().filter(reserves_location=True).first()
        return DayPanel(
            place=area.name,
            day=day,
            rows=_day_rows(item, area, day) if day is not None else (),
            check=EventRoomForm(data, event=self.new_event()).check(),
            has_hours=item is not None,
        )

    def _room_panel(self, room: GuideItem, data: Any, day: date | None) -> DayPanel:
        item = room.equipment
        form = RoomReservationForm(data, rooms=self.room_queryset())
        form.is_valid()
        starts_at, ends_at = form.cleaned_data.get("starts_at"), form.cleaned_data.get("ends_at")
        check, problem = ROOM_FREE, ""
        if day is not None and self.member is not None and starts_at and ends_at and not room.opens_own_page:
            check = item.check_times(starts_at, ends_at)
            problem = "" if check.refuses else room.problem(self.member, starts_at, ends_at)
        return DayPanel(
            place=item.name,
            day=day,
            rows=_day_rows(item, item.area if item.reserves_location else None, day) if day is not None else (),
            check=check,
            problem=problem,
            has_hours=True,
        )


def event_error_steps(form: CommunityEventForm) -> list[int]:
    """The steps a refused event's problems are on, in order; none for a form nothing is wrong with."""
    taken = form.room_check is not None and form.room_check.refuses
    steps = {WHERE} if taken else set()
    for name in form.errors:
        if name == "__all__":
            if len(form.non_field_errors()) > taken:
                steps.add(DETAILS)
        else:
            steps.add(START if name in _START_FIELDS else WHERE if name in _WHERE_FIELDS else DETAILS)
    return sorted(steps)


def room_error_steps(form: RoomReservationForm) -> list[int]:
    """The steps a refused reservation's problems are on: what it is for is on Review, all else on Where and When."""
    return sorted({REVIEW if name == "purpose" else WHERE for name in form.errors})

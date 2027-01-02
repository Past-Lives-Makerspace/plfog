"""Lightweight calendar-entry wrappers.

A guild's CMS classes and orientation slots don't live in ``CalendarEvent`` (the
iCal read-through cache) — class events there have ``guild=None`` and orientation
slots aren't calendar events at all. To show them on the shared calendar grid we
wrap them in objects that duck-type the attributes the calendar templates read
(``templates/hub/partials/calendar_content.html`` and ``calendar_event_item.html``):
``pk, title, start_dt, end_dt, all_day, source, source_key, is_in_progress, url,
location, description, guild, feed``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, quote_plus, urlencode

from django.db import models
from django.utils import timezone
from django.utils.html import format_html, format_html_join

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from django.utils.safestring import SafeString

    from core.models import SiteConfiguration
    from membership.models import (
        CalendarEvent,
        CommunityEvent,
        Equipment,
        EquipmentReservation,
        Guild,
        Member,
        OrientationType,
    )

# Offsets keep synthetic pks clear of real CalendarEvent pks so the shared
# focusEvent() JS and the month_event_pages map keep working untouched.
CLASS_PK_OFFSET = 1_000_000_000
ORIENTATION_PK_OFFSET = 2_000_000_000
EVENT_PK_OFFSET = 3_000_000_000
RESERVATION_PK_OFFSET = 4_000_000_000
#: A season reservation (#1095) repeats once a week, so each copy needs its own pk: offset + row pk * stride + week.
SEASON_PK_OFFSET = 5_000_000_000
SEASON_WEEK_STRIDE = 1000
_OCC_STRIDE = 100  # max occurrences per event per window (a few months of monthly « 100)
ORIENTATION_ITEM_STRIDE = 100  # max items one orientation uses (#658), so a slot on two items keeps two pks

# How far ahead the Events tab looks for a recurring series' next occurrence. A
# year comfortably contains the next hit for any monthly/weekly cadence, so each
# recurring event resolves to one upcoming row instead of its stale anchor date.
_EVENTS_TAB_HORIZON_DAYS = 365


def calendar_day(event: Any) -> date:
    """The local (Portland) date a calendar grid and list draw ``event`` on.

    ``start_dt`` is stored in UTC, so its own ``.date()`` put every event from 5 PM Pacific
    (4 PM in winter) on the next day's cell. A synced all-day event is anchored to local
    midnight (``hub.calendar_service._to_datetime``), which local time keeps on its day; one
    stored at UTC midnight (a bare date read without that anchor) keeps the date it names
    rather than sliding back to the evening before.
    """
    start = event.start_dt
    if event.all_day:
        utc_start = start.astimezone(UTC)
        if utc_start.time() == time.min:
            return utc_start.date()
    return timezone.localtime(start).date()


@dataclass
class CalendarEntry:
    """Duck-types the CalendarEvent attributes the calendar templates read."""

    pk: int
    title: str
    start_dt: datetime
    end_dt: datetime
    source: str
    url: str = ""
    location: str = ""
    description: str = ""
    video_url: str = ""
    all_day: bool = False
    guild: Guild | None = None
    feed: None = None
    # The backing FOG-native event for a "community" entry, so the templates can draw
    # its Google-sync flag and (on the Events tab) its admin Edit/Delete controls.
    # Always None for feed / class / orientation entries.
    community_event: CommunityEvent | None = None
    # Legend key of the CalendarFeed mirroring this event's Google calendar target
    # (e.g. "feed-2"), stamped only on site-wide community entries so a FOG event
    # groups under the matching feed chip instead of a separate "Events" chip.
    # Empty = no mapping → source_key falls back to the raw source ("community").
    feed_key: str = ""
    # The legend chip this entry toggles and colors with on a calendar that passes its own
    # legend (the Orientations and Reservations calendars, #502): an owning guild's pk,
    # "makerspace", or an item's pk. Wins over feed_key; empty everywhere else.
    legend_key: str = ""
    # Shorter text for the grid chip; the list below and the chip's title= keep ``title``.
    chip_title: str = ""
    # The owner line under the title in the list ("Lathe · Woodworking Guild"), for entries
    # whose owner is not simply ``guild``. Empty = the list's usual guild / feed line.
    owner_label: str = ""
    # Whether the booking leaves its space open to others, and its note (#512 part 4): the calendar
    # draws a door on the chip and a line in the list. A feed row has neither, and reads as closed.
    space_open: bool = False
    space_note: str = ""

    @property
    def source_key(self) -> str:
        # A page legend key wins first, then a stamped feed key: the entry toggles and
        # colors with that chip.
        if self.legend_key:
            return self.legend_key
        if self.feed_key:
            return self.feed_key
        # Only classes route by their guild's color. Orientation stays "orientation"
        # and community stays "community" even though those entries also carry a guild
        # object — don't recolor them by guild.
        if self.source == "classes" and self.guild is not None:
            return str(self.guild.pk)
        return self.source

    @property
    def is_in_progress(self) -> bool:
        if self.all_day:
            return False
        return self.start_dt <= timezone.now() < self.end_dt


class CalendarKind(models.TextChoices):
    """What a calendar item is, which the Calendar tab draws as the chip's icon (#512)."""

    EVENT = "event", "Event"
    CLASS = "class", "Class"
    ORIENTATION = "orientation", "Orientation"
    RESERVATION = "reservation", "Reservation"


#: Every source the Calendar tab reads, and the kind it is. A feed row (guild or general) is an event.
KIND_BY_SOURCE: dict[str, CalendarKind] = {
    "guild": CalendarKind.EVENT,
    "general": CalendarKind.EVENT,
    "community": CalendarKind.EVENT,
    "classes": CalendarKind.CLASS,
    "orientation": CalendarKind.ORIENTATION,
    "reservation": CalendarKind.RESERVATION,
}

#: The Calendar tab's What chips (#512 part 2), in order, with the label each reads.
WHAT_CHIP_LABELS: dict[CalendarKind, str] = {
    CalendarKind.EVENT: "Events",
    CalendarKind.CLASS: "Classes",
    CalendarKind.ORIENTATION: "Orientations",
    CalendarKind.RESERVATION: "Reservations",
}


def what_chips(*, reservations: bool) -> list[tuple[CalendarKind, str]]:
    """The What chips to draw: every kind, less Reservations while the ``equipment`` switch is off."""
    return [
        (kind, label) for kind, label in WHAT_CHIP_LABELS.items() if reservations or kind != CalendarKind.RESERVATION
    ]


@dataclass(frozen=True)
class CalendarChip:
    """The legend chips one calendar item answers to, and the one it colours with.

    An item shows only while every chip in ``filters`` is on; ``colour`` keys ``source_colors``.
    Most calendars have one chip per item, its ``source_key``. The Calendar tab (#512 part 2)
    has three groups: whose it is (its guild, or Makerspace), what it is (its kind) and, for
    an event mirrored from or pushed to Google, that feed.
    """

    colour: str
    filters: tuple[str, ...]

    @classmethod
    def single(cls, event: Any) -> CalendarChip:
        """One chip, the item's ``source_key``, for both showing and colour."""
        return cls(colour=event.source_key, filters=(event.source_key,))

    @classmethod
    def on_calendar_tab(cls, event: Any) -> CalendarChip:
        """Whose, what and Google. Colour is whose, except a guild-less feed row keeps its feed's colour."""
        whose = str(event.guild.pk) if event.guild is not None else MAKERSPACE_LEGEND_KEY
        if isinstance(event, CalendarEntry):
            google, feed_row = event.feed_key, False
        else:
            google = f"feed-{event.feed_id}" if event.feed_id else ""
            feed_row = bool(google)
        colour = google if feed_row and event.guild is None else whose
        filters = (whose, KIND_BY_SOURCE[event.source].value, *([google] if google else []))
        return cls(colour=colour, filters=filters)

    @property
    def is_active_call(self) -> SafeString:
        """The Alpine call that is true while every chip is on: ``isActive('3', 'class')``."""
        return format_html("isActive({})", format_html_join(", ", "'{}'", ((key,) for key in self.filters)))


def class_session_entries(fetch_from: date, fetch_to: date, guild: Guild | None = None) -> list[CalendarEntry]:
    """Every still-to-end date of a listed class starting in ``[fetch_from, fetch_to]``, or only ``guild``'s.

    Listed is the catalog's public() rule (published, not private, demo classes behind their
    switch), and a date stays until it ends (#1512): a started series keeps its remaining dates
    on the calendar while the catalog's bookable() has already closed sign-up at the first
    start. ``guild=None`` files each session under its Class Type's guild; a guild takes its
    joint classes too (#1375), and ``listed_under`` never repeats a run, so no session repeats.
    One query.
    """
    from classes.models import ClassOffering, ClassSession

    offerings = ClassOffering.objects.public()
    if guild is not None:
        offerings = offerings.listed_under(guild=guild)
    sessions = ClassSession.objects.filter(
        class_offering_id__in=offerings.values_list("pk", flat=True),
        ends_at__gte=timezone.now(),
        starts_at__date__gte=fetch_from,
        starts_at__date__lte=fetch_to,
    ).select_related("class_offering__class_record", "class_offering__category__guild")
    return [
        CalendarEntry(
            pk=CLASS_PK_OFFSET + session.pk,
            title=session.class_offering.title,
            start_dt=session.starts_at,
            end_dt=session.ends_at,
            source="classes",
            url=session.class_offering.register_path,
            space_open=session.class_offering.space_open,
            space_note=session.class_offering.space_note,
            guild=guild if guild is not None else session.class_offering.category.guild,
        )
        for session in sessions
    ]


#: The Orientations calendar's legend key for types of equipment no guild owns.
MAKERSPACE_LEGEND_KEY = "makerspace"


def _equipment_owner_label(equipment: Equipment) -> str:
    """ "Lathe · Woodworking Guild", or "Loading dock · Makerspace" for a standalone item."""
    return f"{equipment.name} · {equipment.guild.name if equipment.guild else 'Makerspace'}"


def orientation_legend_key(orientation_type: OrientationType) -> str:
    """The Orientations calendar chip a type files under: its guild, its equipment's guild, or Makerspace."""
    if orientation_type.equipment is not None:
        guild_id = orientation_type.equipment.guild_id
        return str(guild_id) if guild_id is not None else MAKERSPACE_LEGEND_KEY
    return str(orientation_type.guild_id)


def orientation_page_entries(
    types: Iterable[OrientationType], fetch_from: date, fetch_to: date, member: Member | None = None
) -> list[CalendarEntry]:
    """Every bookable slot with a seat left, of ``types``, starting in ``[fetch_from, fetch_to]``.

    The Orientations calendar (#502): the chip says the type, the list says the type, its
    owner, the seats left and any discount ``member`` would pay at, the time's own or their first
    orientation's (#1856), and each entry links the type's card on the List view. A
    full slot and a cancelled one are absent: ``bookable()`` drops the cancelled, closed
    and departed, and the seat annotation drops the full, all in one query.
    """
    from membership.models import OrientationSlot

    types = list(types)
    new_type_ids = member.first_discount_type_ids(types) if member is not None else set()
    slots = (
        OrientationSlot.objects.bookable()
        .filter(orientation_type__in=types, starts_at__date__gte=fetch_from, starts_at__date__lte=fetch_to)
        .with_seat_holding_count()
        .select_related(
            "orientation_type",
            "orientation_type__guild",
            "orientation_type__equipment",
            "orientation_type__equipment__guild",
        )
        .order_by("starts_at")
    )
    entries: list[CalendarEntry] = []
    for slot in slots:
        if slot.is_full:
            continue
        orientation_type = slot.orientation_type
        seats = slot.seats_remaining
        price = orientation_type.price_at(slot, is_new=orientation_type.pk in new_type_ids)
        discount = f" · {price.label}" if price.discount_kind else ""
        owner_label = (
            _equipment_owner_label(orientation_type.equipment)
            if orientation_type.equipment is not None
            else orientation_type.owner_name
        )
        entries.append(
            CalendarEntry(
                pk=ORIENTATION_PK_OFFSET + slot.pk,
                title=(
                    f"{orientation_type.name} · {orientation_type.owner_name} · "
                    f"{seats} seat{'' if seats == 1 else 's'} left{discount}"
                ),
                chip_title=orientation_type.name,
                start_dt=slot.starts_at,
                end_dt=slot.ends_at,
                source="orientation",
                url=orientation_type.orientations_page_path(),
                location=slot.location,
                space_open=slot.space_open,
                space_note=slot.space_note,
                legend_key=orientation_legend_key(orientation_type),
                owner_label=owner_label,
            )
        )
    return entries


def _item_day_url(equipment: Equipment, moment: datetime) -> str:
    """The item's page, opened on the local day of ``moment`` when its schedule can show that day.

    The schedule shows today through the booking horizon (:meth:`Equipment.is_within_horizon`);
    a past booking, or one beyond the horizon, links the bare page rather than a ``?day=``
    the page would ignore.
    """
    from django.urls import reverse

    page = reverse("hub_equipment_detail", args=[equipment.slug])
    day = timezone.localdate(moment)
    return f"{page}?day={day.isoformat()}" if equipment.is_within_horizon(day) else page


@dataclass(frozen=True)
class Filing:
    """The legend chip an entry toggles and colours with, the guild it belongs to, and its owner line."""

    legend_key: str
    guild: Guild | None = None
    owner_label: str = ""

    @classmethod
    def under_item(cls, item: Equipment) -> Filing:
        """The Reservations calendar's filing (#502): one chip per item, "Lathe · Woodworking Guild" under it."""
        return cls(legend_key=str(item.pk), owner_label=_equipment_owner_label(item))

    @classmethod
    def under_guild(cls, guild: Guild | None) -> Filing:
        """The Calendar tab's filing (#512): the owning guild's chip and colour, or Makerspace for no guild."""
        if guild is None:
            return cls(legend_key=MAKERSPACE_LEGEND_KEY, owner_label="Makerspace")
        return cls(legend_key=str(guild.pk), guild=guild)


def _season_entries(
    rows: Iterable[EquipmentReservation],
    fetch_from: date,
    fetch_to: date,
    file_under: Callable[[Equipment], Filing],
    reserver: Callable[[EquipmentReservation], str],
) -> list[CalendarEntry]:
    """Each season reservation in ``rows`` as all day entries, once per week of ``[fetch_from, fetch_to]`` it covers (#1095).

    Each copy runs from its week's Monday, or the season's first day, to the end of that week or
    of the season, so every week and every month the bed is held shows it.
    """
    entries: list[CalendarEntry] = []
    for reservation in rows:
        item = reservation.equipment
        filing = file_under(item)
        first_day, last_day = reservation.season_days()
        week = fetch_from - timedelta(days=fetch_from.weekday())
        while week <= min(fetch_to, last_day):
            anchor = max(week, first_day, fetch_from)
            week_end = week + timedelta(days=7)
            if anchor < week_end and anchor <= last_day:
                starts_at = timezone.make_aware(datetime.combine(anchor, time.min))
                ends_at = min(timezone.make_aware(datetime.combine(week_end, time.min)), reservation.ends_at)
                entries.append(
                    CalendarEntry(
                        pk=SEASON_PK_OFFSET
                        + reservation.pk * SEASON_WEEK_STRIDE
                        + (week - first_day + timedelta(days=first_day.weekday())).days // 7 % SEASON_WEEK_STRIDE,
                        title=f"{item.name} · {reserver(reservation)} · Season, {reservation.season_label}",
                        start_dt=starts_at,
                        end_dt=ends_at,
                        all_day=True,
                        source="reservation",
                        space_open=reservation.space_open,
                        space_note=reservation.space_note,
                        url=_item_day_url(item, starts_at),
                        legend_key=filing.legend_key,
                        guild=filing.guild,
                        owner_label=filing.owner_label,
                    )
                )
            week = week_end
    return entries


def confirmed_reservation_entries(
    items: Iterable[Equipment],
    fetch_from: date,
    fetch_to: date,
    *,
    file_under: Callable[[Equipment], Filing] = Filing.under_item,
    name_reservers: bool = True,
) -> list[CalendarEntry]:
    """The confirmed reservations on ``items`` in ``[fetch_from, fetch_to]``, filed by ``file_under``.

    A reservation reads "Laser cutter · Sam R.", or "Laser cutter · Reserved" when
    ``name_reservers`` is off (a signed out visitor on the public Calendar). A request
    awaiting approval, a cancelled reservation and a manager's block on a tool (#657) are absent.
    A room or space reads what it is for, "Visual Arts · Guild Meeting" (#1952), a hold included. A
    season reservation (#1095) is an all day entry once in every week it covers
    (:func:`_season_entries`), since the grid draws an entry on its first day only. One query.
    """
    from django.db.models import Q

    from membership.models import Equipment, EquipmentReservation

    def reserver(reservation: EquipmentReservation) -> str:
        if not name_reservers:
            return "Reserved"
        in_a_room = reservation.equipment.kind != Equipment.Kind.TOOL
        return (reservation.purpose if in_a_room else "") or reservation.member.short_name

    window_starts_at = timezone.make_aware(datetime.combine(fetch_from, time.min))
    window_ends_at = timezone.make_aware(datetime.combine(fetch_to + timedelta(days=1), time.min))
    rows = list(
        EquipmentReservation.objects.confirmed()
        # A manager's block on a tool stays off the calendar feed (#657); a room held for something is on it (#1952).
        .exclude(kind=EquipmentReservation.Kind.BLOCK, equipment__kind=Equipment.Kind.TOOL)
        .filter(equipment__in=items)
        .filter(
            # A time slot starts in the window; a season (#1095) only has to overlap it.
            Q(is_season=False, starts_at__date__gte=fetch_from, starts_at__date__lte=fetch_to)
            | Q(is_season=True, starts_at__lt=window_ends_at, ends_at__gt=window_starts_at)
        )
        .select_related("equipment", "equipment__guild", "member")
        .order_by("starts_at")
    )
    entries = _season_entries([row for row in rows if row.is_season], fetch_from, fetch_to, file_under, reserver)
    for reservation in rows:
        if reservation.is_season:
            continue
        item = reservation.equipment
        filing = file_under(item)
        entries.append(
            CalendarEntry(
                pk=RESERVATION_PK_OFFSET + reservation.pk,
                title=f"{item.name} · {reserver(reservation)}",
                start_dt=reservation.starts_at,
                end_dt=reservation.ends_at,
                source="reservation",
                space_open=reservation.space_open,
                space_note=reservation.space_note,
                url=_item_day_url(item, reservation.starts_at),
                legend_key=filing.legend_key,
                guild=filing.guild,
                owner_label=filing.owner_label,
            )
        )
    return entries


def reservation_entries(items: Iterable[Equipment], fetch_from: date, fetch_to: date) -> list[CalendarEntry]:
    """What is taken on ``items`` in ``[fetch_from, fetch_to]``: confirmed reservations and booked orientations.

    The Reservations calendar (#502). A reservation reads "Laser cutter · Sam R."
    (:func:`confirmed_reservation_entries`); an orientation slot holding a seat on a type that
    uses an item reads "Lathe · Orientation", because a booked orientation occupies the
    machine; a slot whose type lists two of the items (#658) files under both. Every entry
    files under its item's legend chip and links the item's page on that day. An open,
    unbooked slot is absent. Three queries however many items.
    """
    from django.db.models import Prefetch

    from membership.models import Equipment, OrientationSlot

    item_list = list(items)
    entries = confirmed_reservation_entries(item_list, fetch_from, fetch_to)
    holds = (
        OrientationSlot.objects.holding_seats()
        .filter(
            orientation_type__uses_equipment__in=item_list,
            starts_at__date__gte=fetch_from,
            starts_at__date__lte=fetch_to,
        )
        .select_related("orientation_type")
        .prefetch_related(
            Prefetch(
                "orientation_type__uses_equipment",
                queryset=Equipment.objects.filter(pk__in=[item.pk for item in item_list])
                .select_related("guild")
                .order_by("name", "pk"),
                to_attr="listed_items",
            )
        )
        .order_by("starts_at")
    )
    for slot in holds:
        # One entry per listed item (#658): the slot holds each of them. The position keeps
        # the pks apart when one slot files under two items.
        for position, item in enumerate(slot.orientation_type.listed_items):
            entries.append(
                CalendarEntry(
                    pk=ORIENTATION_PK_OFFSET + slot.pk * ORIENTATION_ITEM_STRIDE + position,
                    title=f"{item.name} · Orientation",
                    start_dt=slot.starts_at,
                    end_dt=slot.ends_at,
                    source="orientation",
                    url=_item_day_url(item, slot.starts_at),
                    location=slot.location,
                    space_open=slot.space_open,
                    space_note=slot.space_note,
                    legend_key=str(item.pk),
                    owner_label=_equipment_owner_label(item),
                )
            )
    return entries


def booked_orientation_entries(fetch_from: date, fetch_to: date, guild: Guild | None = None) -> list[CalendarEntry]:
    """Every orientation slot starting in ``[fetch_from, fetch_to]`` that holds at least one booking (#512).

    The Calendar tab's orientations: ``holding_seats`` drops a cancelled slot and an open one
    nobody booked. Each reads as its type, files under the type's guild (its own, or its
    equipment's) or Makerspace, and links the type's card on the Orientations page. ``guild``
    keeps only the slots filed under it. One query.
    """
    from django.db.models import Q

    from membership.models import OrientationSlot

    slots = OrientationSlot.objects.holding_seats().filter(
        starts_at__date__gte=fetch_from, starts_at__date__lte=fetch_to
    )
    if guild is not None:
        slots = slots.filter(
            Q(orientation_type__equipment__guild=guild)
            | Q(orientation_type__equipment__isnull=True, orientation_type__guild=guild)
        )
    slots = slots.select_related("orientation_type__guild", "orientation_type__equipment__guild").order_by("starts_at")
    entries: list[CalendarEntry] = []
    for slot in slots:
        orientation_type = slot.orientation_type
        equipment = orientation_type.equipment
        filing = Filing.under_guild(equipment.guild if equipment is not None else orientation_type.guild)
        entries.append(
            CalendarEntry(
                pk=ORIENTATION_PK_OFFSET + slot.pk,
                title=orientation_type.name,
                start_dt=slot.starts_at,
                end_dt=slot.ends_at,
                source="orientation",
                url=orientation_type.orientations_page_path(),
                location=slot.location,
                space_open=slot.space_open,
                space_note=slot.space_note,
                legend_key=filing.legend_key,
                guild=filing.guild,
                owner_label=filing.owner_label,
            )
        )
    return entries


def calendar_tab_entries(
    fetch_from: date, fetch_to: date, *, reservations: bool, name_reservers: bool, guild: Guild | None = None
) -> list[CalendarEntry]:
    """The Calendar's classes, booked orientations and confirmed reservations in ``[fetch_from, fetch_to]`` (#512).

    Published events come from :func:`community_event_entries` beside these. Each entry files
    under its owning guild, so it takes that guild's colour and toggles with that guild's chip.
    ``reservations`` is the ``equipment`` feature switch; ``name_reservers`` is whether the viewer
    is signed in, since the Calendar is public. ``guild`` is a guild page's
    calendar, the same items filtered to that guild (#512 part 3). Three queries.
    """
    from membership.models import Equipment

    entries = [
        *class_session_entries(fetch_from, fetch_to, guild=guild),
        *booked_orientation_entries(fetch_from, fetch_to, guild=guild),
    ]
    if reservations:
        items = Equipment.objects.active()
        entries += confirmed_reservation_entries(
            items if guild is None else items.filter(guild=guild),
            fetch_from,
            fetch_to,
            file_under=lambda item: Filing.under_guild(item.guild),
            name_reservers=name_reservers,
        )
    return entries


def google_target_feed_keys() -> dict[str, str]:
    """Map each Google calendar target (``"public"``/``"member"``) to the legend key
    of the ``CalendarFeed`` that mirrors that Google calendar.

    A feed "mirrors" a target when its iCal URL embeds the target's configured
    calendar id (raw or percent-encoded — Google iCal URLs encode the ``@``). A
    target whose calendar id is unset, or matches no feed, is simply absent from
    the result, so callers fall back to the generic "community" key for it.
    """
    from core.models import CalendarFeed, SiteConfiguration

    config = SiteConfiguration.load()
    target_ids = {
        "member": config.member_google_calendar_id,
        "public": config.public_google_calendar_id,
    }
    feeds = list(CalendarFeed.objects.filter(ical_url__gt=""))
    keys: dict[str, str] = {}
    for target, calendar_id in target_ids.items():
        if not calendar_id:
            continue
        for feed in feeds:
            if calendar_id in feed.ical_url or quote(calendar_id, safe="") in feed.ical_url:
                keys[target] = f"feed-{feed.pk}"
                break
    return keys


def community_event_entries(fetch_from: date, fetch_to: date, guild: Guild | None = None) -> list[CalendarEntry]:
    """Build synthetic calendar entries for FOG-native ``CommunityEvent`` rows that
    contribute an occurrence to ``[fetch_from, fetch_to]``.

    A monthly series expands to one entry per in-window occurrence; a non-recurring
    event yields a single entry. ``guild=None`` returns site-wide + every guild's
    events (the Community Calendar); a guild returns just that guild's events.
    """
    from membership.models import CommunityEvent

    # Only PUBLISHED events surface on the calendar — pending/changes-requested/declined
    # member proposals must never leak onto the public grid.
    qs = CommunityEvent.objects.published().candidates_for_window(fetch_from, fetch_to)
    if guild is not None:
        qs = qs.for_guild(guild)

    # Each entry adopts the feed chip matching its Google target, so it also toggles with
    # that feed's chip in the Google row, on the Calendar and on a guild page alike.
    feed_keys = google_target_feed_keys()

    entries: list[CalendarEntry] = []
    for ev in qs.with_skips().select_related("guild"):
        duration = ev.ends_at - ev.starts_at
        for i, occ_start in enumerate(ev.occurrences_in(fetch_from, fetch_to)):
            entries.append(
                CalendarEntry(
                    # Unique synthetic pk per occurrence: base offset + ev.pk*stride + index.
                    pk=EVENT_PK_OFFSET + ev.pk * _OCC_STRIDE + i,
                    title=ev.title,
                    start_dt=occ_start,
                    end_dt=occ_start + duration,
                    source="community",
                    url=ev.public_url_on(occ_start),
                    location=ev.location,
                    description=ev.description_text,
                    video_url=ev.video_url,
                    all_day=False,
                    guild=ev.guild,
                    community_event=ev,
                    space_open=ev.space_open,
                    space_note=ev.space_note,
                    feed_key=feed_keys.get(ev.google_calendar_target, ""),
                )
            )
    return entries


def pushed_uids() -> set[str]:
    """The iCal UIDs of everything FOG itself pushed to Google, for an ``exclude(uid__in=...)``.

    The calendars FOG pushes to are the ones the general feeds read back, so a pushed event, or a
    pushed class date since #1512, returns as a ``CalendarEvent`` under its Google UID. The Events
    tab and Home's Next Council Meeting (#1513) drop that echo with the one rule every other reader
    of the general feed uses (``hub.calendar_service.pushed_google_uids``), so nothing of ours is
    listed twice.
    """
    from hub.calendar_service import pushed_google_uids

    return pushed_google_uids()


def upcoming_calendar_events() -> list[Any]:
    """Every upcoming event on the shared Community Calendar as one sorted list.

    This is the source for the Community Calendar's **Events tab**, built so the tab
    lists nothing narrower than the grid: the read-through general / class
    ``CalendarEvent`` rows (echo-deduped exactly like the grid; a guild's own feed stays on
    its guild page, #1719) *plus* one entry per
    published ``CommunityEvent`` at its next occurrence. A recurring series collapses
    to a single upcoming row (its next hit), so admins get one Edit/Delete affordance
    per event rather than one per occurrence.
    """
    from membership.models import CalendarEvent, CommunityEvent

    now = timezone.now()
    # The local date: from 5 PM in Portland the UTC date is tomorrow, which skipped tonight's date.
    today = timezone.localdate(now)
    horizon = today + timedelta(days=_EVENTS_TAB_HORIZON_DAYS)

    # General / class iCal rows still upcoming, minus the iCal echo of any event or
    # class date FOG itself pushed to Google (``pushed_uids``) — the same de-dup the grid
    # applies, so nothing of ours is listed twice.
    entries: list[Any] = list(
        CalendarEvent.objects.on_shared_calendar()
        .upcoming()
        .exclude(uid__in=pushed_uids())
        .select_related("guild", "feed")
    )

    # One entry per published CommunityEvent, anchored on its next (or in-progress) occurrence.
    # Same feed-key stamping as the site-wide grid, so the Events tab lists each FOG
    # event under the same chip/color as its grid rendering.
    feed_keys = google_target_feed_keys()
    for ev in CommunityEvent.objects.published().upcoming().with_skips().select_related("guild"):
        duration = ev.ends_at - ev.starts_at
        upcoming_occ = [occ for occ in ev.occurrences_in(today, horizon) if occ + duration >= now]
        # No in-window occurrence → a still-running non-recurring event (started before
        # today) or one starting past the horizon: fall back to its own start.
        start = upcoming_occ[0] if upcoming_occ else ev.starts_at
        entries.append(
            CalendarEntry(
                pk=EVENT_PK_OFFSET + ev.pk * _OCC_STRIDE,
                title=ev.title,
                start_dt=start,
                end_dt=start + duration,
                source="community",
                url=ev.public_url_on(start),
                location=ev.location,
                description=ev.description_text,
                video_url=ev.video_url,
                guild=ev.guild,
                community_event=ev,
                space_open=ev.space_open,
                space_note=ev.space_note,
                feed_key=feed_keys.get(ev.google_calendar_target, ""),
            )
        )
    return sorted(entries, key=lambda e: e.start_dt)


def google_calendar_subscribe_url(calendar_id: str) -> str:
    """A ``webcal://`` subscribe URL for a Google Calendar's public iCal feed.

    Members' calendar apps open a ``webcal://`` link as a live subscription (Apple
    Calendar, Google Calendar, Outlook), so the feed stays up to date. Returns an
    empty string when no calendar id is configured, so the template can hide the link.

    Args:
        calendar_id: The Google Calendar ID (e.g. ``"...@group.calendar.google.com"``).
    """
    if not calendar_id:
        return ""
    return f"webcal://calendar.google.com/calendar/ical/{quote(calendar_id, safe='')}/public/basic.ics"


def google_calendar_add_url(calendar_id: str) -> str:
    """Google Calendar's own "add this calendar" link for a public calendar.

    Android has no handler for ``webcal://``, in Chrome or in the app, and Google Calendar
    on the desktop does not open one either. This link opens the Google Calendar app or
    site with the calendar ready to add, and being a plain ``https`` URL on another host,
    the native shells hand it to the system. Returns an empty string when no calendar id
    is configured, so the template can hide the link.
    """
    if not calendar_id:
        return ""
    return f"https://calendar.google.com/calendar/r?cid={quote(calendar_id, safe='')}"


def calendar_subscribe_links(config: SiteConfiguration) -> list[dict[str, str]]:
    """The Subscribe menu's rows: each configured Google calendar with both link forms.

    An event is pushed to exactly one of the two calendars (``CommunityEvent.google_calendar_target``),
    so a member who wants everything subscribes to both. The menu groups the rows by calendar
    app (Apple Calendar via ``webcal``, Google Calendar via its add link), because that is the
    choice a member actually makes. A calendar with no id configured has no row.
    """
    rows = []
    for key, label, calendar_id in (
        ("member", "Member calendar", config.member_google_calendar_id),
        ("public", "Public calendar", config.public_google_calendar_id),
    ):
        if calendar_id:
            rows.append(
                {
                    "key": key,
                    "label": label,
                    "webcal_url": google_calendar_subscribe_url(calendar_id),
                    "google_url": google_calendar_add_url(calendar_id),
                }
            )
    return rows


# Google rejects a link past roughly 8 KB. The limit is on the encoded description, because
# accented text and emoji encode to many bytes per character.
_GOOGLE_EVENT_DETAILS_LIMIT = 3000


def _trim_to_encoded_length(text: str, limit: int) -> str:
    """The longest prefix of ``text`` whose URL encoding fits in ``limit`` bytes."""
    used = 0
    for index, char in enumerate(text):
        used += len(quote_plus(char))
        if used > limit:
            return text[:index]
    return text


def google_calendar_event_url(event: CommunityEvent, start: datetime, page_url: str = "") -> str:
    """Google Calendar's "create this event" link for one event, for the Add to calendar menu.

    Opens Google Calendar (the app on a phone, the site on a desktop) with the title, times,
    place and description filled in, so a member adds the one event they care about rather
    than subscribing to the whole makerspace calendar. A plain ``https`` URL on another host,
    so it works in every browser and the native shells hand it to the system, where the
    ``.ics`` download does nothing. The times are the date that begins at ``start``, the one
    the event page shows (``CommunityEvent.occurrence_start``), and a recurring series carries
    its ``RRULE`` from there, as the ``.ics`` does. The details end with the video link, when
    there is one, and the event page's link, so the entry leads back here.

    Times go in the makerspace's local time with its zone named (``ctz``), because the
    ``RRULE``'s weekday is the local one: in UTC an evening series would land a day late for
    anyone whose own calendar is not on Pacific time.
    """
    details = _trim_to_encoded_length(event.description_text, _GOOGLE_EVENT_DETAILS_LIMIT)
    for link in (event.video_url, page_url):
        if link:
            details = f"{details}\n\n{link}" if details else link
    end = start + (event.ends_at - event.starts_at)
    return _google_render_url(
        event.title, _google_dates(start, end), details=details, location=event.location, rrule=event.ical_rrule()
    )


def google_calendar_entry_url(entry: CalendarEvent) -> str:
    """Google Calendar's "create this event" link for one synced row (#1513): its title, times, place and description.

    Home's Next Council Meeting offers it for a General Calendar entry, which has no event page of its own, so the
    details are the entry's description alone. An all day row goes as dates, the UTC ones the ``.ics`` export writes.
    """
    if entry.all_day:
        dates = "/".join(moment.astimezone(UTC).strftime("%Y%m%d") for moment in (entry.start_dt, entry.end_dt))
    else:
        dates = _google_dates(entry.start_dt, entry.end_dt)
    details = _trim_to_encoded_length(entry.description, _GOOGLE_EVENT_DETAILS_LIMIT)
    return _google_render_url(entry.title, dates, details=details, location=entry.location)


def _google_dates(start: datetime, end: datetime) -> str:
    """Google's ``dates`` value for a timed event: the local wall clock, with ``ctz`` naming the zone."""
    return "/".join(timezone.localtime(moment).strftime("%Y%m%dT%H%M%S") for moment in (start, end))


def _google_render_url(title: str, dates: str, *, details: str, location: str, rrule: str = "") -> str:
    """The ``calendar/render?action=TEMPLATE`` link the two builders above share; blank parts are left out."""
    params = {"action": "TEMPLATE", "text": title, "dates": dates, "ctz": timezone.get_default_timezone_name()}
    if details:
        params["details"] = details
    if location:
        params["location"] = location
    if rrule:
        params["recur"] = f"RRULE:{rrule}"
    return f"https://calendar.google.com/calendar/render?{urlencode(params)}"

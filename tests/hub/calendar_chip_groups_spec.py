"""The Calendar tab's chip row splits into Whose, What and Google (#512 part 2)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from django.contrib.auth.models import AnonymousUser
from django.template import Context, Template
from django.test import Client, RequestFactory
from django.utils import timezone

from classes.factories import CategoryFactory, ClassOfferingFactory, ClassSessionFactory
from classes.models import ClassOffering
from core.features import FeatureState
from core.models import CalendarFeed, FeatureSwitch, SiteConfiguration
from hub.calendar_entries import MAKERSPACE_LEGEND_KEY, CalendarChip, CalendarKind, what_chips
from hub.views import _COMMUNITY_CALENDAR_COLOR, _get_calendar_context
from membership.models import CalendarEvent, CommunityEvent, OrientationBooking
from tests.membership.factories import (
    CommunityEventFactory,
    EquipmentFactory,
    EquipmentReservationFactory,
    GuildFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db


def _request() -> Any:
    request = RequestFactory().get("/calendar/")
    request.user = AnonymousUser()
    return request


def _soon(days: int = 2) -> Any:
    return timezone.now() + timedelta(days=days)


def _equipment_on() -> None:
    FeatureSwitch.objects.update_or_create(feature_key="equipment", defaults={"state": FeatureState.ON})


def _seed_guild(guild: Any, name: str) -> None:
    """One of each kind for ``guild``: an event, a class, a booked orientation and a reservation."""
    start = _soon(1)
    CommunityEventFactory(guild=guild, title=f"{name} Social", starts_at=start, ends_at=start + timedelta(hours=2))
    offering = ClassOfferingFactory(
        category=CategoryFactory(guild=guild), status=ClassOffering.Status.PUBLISHED, title=f"{name} Class"
    )
    ClassSessionFactory(class_offering=offering, starts_at=_soon(3), ends_at=_soon(3) + timedelta(hours=2))
    slot = OrientationSlotFactory(
        guild=guild, orientation_type=OrientationTypeFactory(guild=guild, name=f"{name} Orientation")
    )
    OrientationBookingFactory(slot=slot, status=OrientationBooking.Status.CONFIRMED)
    EquipmentReservationFactory(equipment=EquipmentFactory(name=f"{name} press", guild=guild))


def _chips(ctx: dict[str, Any]) -> dict[str, CalendarChip]:
    return {entry.title.split(" · ")[0]: CalendarChip.on_calendar_tab(entry) for entry in ctx["month_events"]}


def _public_feed() -> CalendarFeed:
    config = SiteConfiguration.load()
    config.public_google_calendar_id = "public@group.calendar.google.com"
    config.save()
    return CalendarFeed.objects.create(
        name="Past Lives Public",
        ical_url="https://calendar.google.com/calendar/ical/public%40group.calendar.google.com/public/basic.ics",
        color="#a0679a",
    )


def describe_the_whose_group():
    def it_files_every_kind_a_guild_owns_under_that_guilds_chip():
        _equipment_on()
        printmaking, ceramics = GuildFactory(name="Printmaking"), GuildFactory(name="Ceramics")
        _seed_guild(printmaking, "Print")
        _seed_guild(ceramics, "Clay")
        chips = _chips(_get_calendar_context(_request()))
        for title in ("Print Social", "Print Class", "Print Orientation", "Print press"):
            assert chips[title].filters[0] == str(printmaking.pk)
            assert chips[title].colour == str(printmaking.pk)
        for title in ("Clay Social", "Clay Class", "Clay Orientation", "Clay press"):
            assert str(printmaking.pk) not in chips[title].filters

    def it_counts_a_guilds_own_event_toward_its_chip():
        # The case that failed before #512 part 2: an event alone earned its guild no chip.
        guild = GuildFactory(name="Printmaking", calendar_url="", calendar_color="#8b5cf6")
        CommunityEventFactory(
            guild=guild, title="Print Social", starts_at=_soon(), ends_at=_soon() + timedelta(hours=1)
        )
        ctx = _get_calendar_context(_request())
        assert ctx["legend_guilds"] == [guild]
        assert ctx["source_colors"][str(guild.pk)] == "#8b5cf6"
        assert _chips(ctx)["Print Social"].filters[0] == str(guild.pk)

    def it_draws_a_guild_chip_for_a_guild_with_only_an_event(client: Client):
        guild = GuildFactory(name="Printmaking", calendar_url="")
        CommunityEventFactory(
            guild=guild, title="Print Social", starts_at=_soon(), ends_at=_soon() + timedelta(hours=1)
        )
        html = client.get("/calendar/").content.decode()
        whose = html.split('aria-label="Whose"', 1)[1].split('aria-label="What"', 1)[0]
        assert f"toggleFilter('{guild.pk}')" in whose
        assert "toggleFilter('makerspace')" not in whose

    def it_fixes_a_guild_pages_whose_to_that_guild():
        # A guild page is the Calendar filtered to the guild (#512 part 3): Whose is it alone.
        guild = GuildFactory(calendar_url="")
        CommunityEventFactory(
            guild=guild, title="Guild Social", starts_at=_soon(), ends_at=_soon() + timedelta(hours=1)
        )
        ctx = _get_calendar_context(_request(), guild=guild)
        assert ctx["legend_guilds"] == [guild]
        assert ctx["has_makerspace_items"] is False
        assert [label for _kind, label in ctx["what_chips"]][:3] == ["Events", "Classes", "Orientations"]


def describe_the_makerspace_chip():
    def it_covers_guildless_items_in_the_makerspace_colour():
        _equipment_on()
        CommunityEventFactory(
            community=True, title="Open Studio", starts_at=_soon(), ends_at=_soon() + timedelta(hours=1)
        )
        EquipmentReservationFactory(equipment=EquipmentFactory(name="Loading dock", guild=None))
        ctx = _get_calendar_context(_request())
        chips = _chips(ctx)
        assert chips["Open Studio"].filters == (MAKERSPACE_LEGEND_KEY, "event")
        assert chips["Loading dock"].filters == (MAKERSPACE_LEGEND_KEY, "reservation")
        assert chips["Open Studio"].colour == MAKERSPACE_LEGEND_KEY
        assert ctx["has_makerspace_items"] is True
        assert ctx["source_colors"][MAKERSPACE_LEGEND_KEY] == _COMMUNITY_CALENDAR_COLOR

    def it_draws_the_chip_and_the_list_line(client: Client):
        CommunityEventFactory(
            community=True, title="Open Studio", starts_at=_soon(), ends_at=_soon() + timedelta(hours=1)
        )
        html = client.get("/calendar/").content.decode()
        assert "toggleFilter('makerspace')" in html
        assert "Makerspace · Event" in html

    def it_is_absent_while_every_item_has_a_guild():
        guild = GuildFactory()
        CommunityEventFactory(
            guild=guild, title="Guild Social", starts_at=_soon(), ends_at=_soon() + timedelta(hours=1)
        )
        assert _get_calendar_context(_request())["has_makerspace_items"] is False


def describe_the_what_group():
    def it_names_each_items_kind_beside_its_whose_chip():
        _equipment_on()
        guild = GuildFactory(name="Printmaking")
        _seed_guild(guild, "Print")
        chips = _chips(_get_calendar_context(_request()))
        assert {title: chip.filters[1] for title, chip in chips.items()} == {
            "Print Social": "event",
            "Print Class": "class",
            "Print Orientation": "orientation",
            "Print press": "reservation",
        }

    def it_lists_the_four_kinds_and_drops_reservations_while_equipment_is_off():
        assert [label for _kind, label in what_chips(reservations=True)] == [
            "Events",
            "Classes",
            "Orientations",
            "Reservations",
        ]
        assert CalendarKind.RESERVATION not in [kind for kind, _label in what_chips(reservations=False)]

    def it_draws_each_what_chip_with_its_kind_icon(client: Client):
        _equipment_on()
        html = client.get("/calendar/").content.decode()
        what = html.split('aria-label="What"', 1)[1].split("pl-calendar-events-area", 1)[0]
        for kind in ("event", "class", "orientation", "reservation"):
            assert f"toggleFilter('{kind}')" in what
        assert what.count('class="pl-calendar-filter__icon"') == 4
        assert "Reservations" in what


def describe_the_google_group():
    def it_also_ties_a_mapped_event_to_its_feed_and_keeps_the_whose_colour():
        feed = _public_feed()
        guild = GuildFactory(name="Printmaking")
        CommunityEventFactory(
            guild=guild,
            title="Print Social",
            starts_at=_soon(),
            ends_at=_soon() + timedelta(hours=1),
            google_calendar_target=CommunityEvent.GoogleCalendarTarget.PUBLIC,
        )
        CommunityEventFactory(
            community=True,
            title="Potluck",
            starts_at=_soon(),
            ends_at=_soon() + timedelta(hours=1),
            google_calendar_target=CommunityEvent.GoogleCalendarTarget.PUBLIC,
        )
        chips = _chips(_get_calendar_context(_request()))
        assert chips["Print Social"] == CalendarChip(
            colour=str(guild.pk), filters=(str(guild.pk), "event", f"feed-{feed.pk}")
        )
        assert chips["Potluck"].colour == MAKERSPACE_LEGEND_KEY

    def it_keeps_a_guildless_feed_row_in_its_feed_colour():
        feed = _public_feed()
        CalendarEvent.objects.create(
            feed=feed,
            source=CalendarEvent.Source.GENERAL,
            uid="shop-closed",
            title="Shop Closed",
            start_dt=_soon(),
            end_dt=_soon() + timedelta(hours=8),
            fetched_at=timezone.now(),
        )
        chip = _chips(_get_calendar_context(_request()))["Shop Closed"]
        assert chip == CalendarChip(
            colour=f"feed-{feed.pk}", filters=(MAKERSPACE_LEGEND_KEY, "event", f"feed-{feed.pk}")
        )

    def it_gives_a_guilds_own_calendar_row_no_google_chip():
        guild = GuildFactory(name="Ceramics", calendar_url="https://example.com/ceramics.ics")
        CalendarEvent.objects.create(
            guild=guild,
            source=CalendarEvent.Source.GUILD,
            uid="glaze-night",
            title="Glaze Night",
            start_dt=_soon(),
            end_dt=_soon() + timedelta(hours=2),
            fetched_at=timezone.now(),
        )
        chip = _chips(_get_calendar_context(_request(), guild=guild))["Glaze Night"]
        assert chip == CalendarChip(colour=str(guild.pk), filters=(str(guild.pk), "event"))


def describe_showing_an_item():
    def it_shows_an_item_only_while_every_one_of_its_chips_is_on(client: Client):
        guild = GuildFactory(name="Printmaking")
        CommunityEventFactory(
            guild=guild, title="Print Social", starts_at=_soon(), ends_at=_soon() + timedelta(hours=1)
        )
        html = client.get("/calendar/").content.decode()
        assert f"isActive('{guild.pk}', 'event')" in html
        # The filter state checks every key it is handed.
        assert "isActive(...keys) { return keys.every(" in html

    def it_keeps_one_key_per_item_on_every_other_calendar():
        guild = GuildFactory()
        CommunityEventFactory(
            guild=guild, title="Guild Social", starts_at=_soon(), ends_at=_soon() + timedelta(hours=1)
        )
        entry = _get_calendar_context(_request(), guild=guild)["month_events"][0]
        chip = Template("{% load hub_tags %}{% calendar_chip event calendar_kinds as chip %}{{ chip.is_active_call }}")
        assert chip.render(Context({"event": entry})) == "isActive('community')"


def describe_saved_toggles():
    def it_resets_the_old_toggles_once_and_saves_under_a_new_key(client: Client):
        html = client.get("/calendar/").content.decode()
        assert "'calGuildClassesRollout', 'calFiltersOff'].forEach(k => localStorage.removeItem(k))" in html
        assert "localStorage.getItem('calChipsOff')" in html
        assert "localStorage.setItem('calChipsOff'" in html

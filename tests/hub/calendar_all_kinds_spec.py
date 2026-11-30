"""The Calendar tab shows all four kinds of booking in one grid (#512 part 1)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from django.contrib.auth.models import AnonymousUser, User
from django.db import connection
from django.test import Client, RequestFactory
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from classes.factories import CategoryFactory, ClassOfferingFactory, ClassSessionFactory
from classes.models import ClassOffering
from core.features import FeatureState
from core.models import FeatureSwitch
from hub.calendar_entries import CLASS_PK_OFFSET, KIND_BY_SOURCE, MAKERSPACE_LEGEND_KEY, CalendarKind
from hub.templatetags.hub_tags import calendar_kind
from hub.views import _get_calendar_context
from membership.models import CalendarEvent, EquipmentReservation, OrientationBooking
from tests.membership.factories import (
    CommunityEventFactory,
    EquipmentFactory,
    EquipmentReservationFactory,
    GuildFactory,
    MemberFactory,
    MembershipPlanFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db


def _request(user: Any = None) -> Any:
    request = RequestFactory().get("/calendar/")
    request.user = user if user is not None else AnonymousUser()
    return request


def _signed_in() -> User:
    return User.objects.create_user(username="calendar-viewer", password="pw")


def _soon(days: int = 2) -> Any:
    return timezone.now() + timedelta(days=days)


def _class(guild: Any, title: str = "Intro to Linocut", days: int = 3) -> Any:
    offering = ClassOfferingFactory(
        category=CategoryFactory(guild=guild), status=ClassOffering.Status.PUBLISHED, title=title
    )
    start = _soon(days)
    return ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + timedelta(hours=2))


def _booked_slot(guild: Any, name: str = "Etching Press") -> Any:
    slot = OrientationSlotFactory(guild=guild, orientation_type=OrientationTypeFactory(guild=guild, name=name))
    OrientationBookingFactory(slot=slot, status=OrientationBooking.Status.CONFIRMED)
    return slot


def _reservation(guild: Any, item: str = "Etching press", **kwargs: Any) -> Any:
    member = MemberFactory(full_legal_name="Dana Rivers", preferred_name="")
    return EquipmentReservationFactory(equipment=EquipmentFactory(name=item, guild=guild), member=member, **kwargs)


def _seed_one_of_each(guild: Any, suffix: str = "") -> None:
    start = _soon(1)
    CommunityEventFactory(guild=guild, title="Glaze Night", starts_at=start, ends_at=start + timedelta(hours=2))
    _class(guild, title=f"Intro to Linocut{suffix}")
    _booked_slot(guild)
    _reservation(guild)


def _shown(ctx: dict[str, Any]) -> dict[str, Any]:
    return {entry.title: entry for entry in ctx["month_events"]}


def describe_the_calendar_tab():
    def it_shows_all_four_kinds_in_one_grid():
        guild = GuildFactory(name="Printmaking")
        _seed_one_of_each(guild)
        shown = _shown(_get_calendar_context(_request(_signed_in())))
        assert {title: entry.source for title, entry in shown.items()} == {
            "Glaze Night": "community",
            "Intro to Linocut": "classes",
            "Etching Press": "orientation",
            "Etching press · Dana R.": "reservation",
        }

    def it_files_a_class_an_orientation_and_a_reservation_under_their_guild():
        guild = GuildFactory(name="Printmaking", calendar_color="#8b5cf6")
        _seed_one_of_each(guild)
        ctx = _get_calendar_context(_request(_signed_in()))
        shown = _shown(ctx)
        for title in ("Intro to Linocut", "Etching Press", "Etching press · Dana R."):
            assert shown[title].source_key == str(guild.pk)
        assert ctx["source_colors"][str(guild.pk)] == "#8b5cf6"
        assert guild in ctx["legend_guilds"]

    def it_files_a_guildless_reservation_and_orientation_under_makerspace():
        item = EquipmentFactory(name="Loading dock", guild=None)
        EquipmentReservationFactory(equipment=item)
        slot = OrientationSlotFactory(equipment_owned=True)
        OrientationBookingFactory(slot=slot, status=OrientationBooking.Status.REQUESTED)
        ctx = _get_calendar_context(_request(_signed_in()))
        kinds = {entry.source: entry for entry in ctx["month_events"]}
        assert kinds["reservation"].source_key == MAKERSPACE_LEGEND_KEY
        assert kinds["orientation"].source_key == MAKERSPACE_LEGEND_KEY
        assert kinds["reservation"].owner_label == "Makerspace"
        assert MAKERSPACE_LEGEND_KEY in ctx["source_colors"]

    def it_leaves_out_an_orientation_slot_nobody_booked():
        guild = GuildFactory()
        OrientationSlotFactory(guild=guild, orientation_type=OrientationTypeFactory(guild=guild, name="Open Lathe"))
        _booked_slot(guild, name="Booked Lathe")
        titles = set(_shown(_get_calendar_context(_request())))
        assert "Booked Lathe" in titles
        assert "Open Lathe" not in titles

    def it_leaves_out_a_cancelled_reservation():
        guild = GuildFactory()
        _reservation(guild, item="Kept press")
        _reservation(guild, item="Cancelled press", status=EquipmentReservation.Status.CANCELLED)
        titles = set(_shown(_get_calendar_context(_request(_signed_in()))))
        assert "Kept press · Dana R." in titles
        assert not [title for title in titles if title.startswith("Cancelled press")]

    def it_names_the_reserver_only_to_a_signed_in_viewer():
        # The Calendar is public and indexed (#1259): a signed out visitor never reads a member's name.
        _reservation(GuildFactory())
        assert "Etching press · Dana R." in _shown(_get_calendar_context(_request(_signed_in())))
        signed_out = _shown(_get_calendar_context(_request()))
        assert "Etching press · Reserved" in signed_out
        assert not [title for title in signed_out if "Dana" in title]

    def it_leaves_reservations_off_while_the_equipment_switch_is_off():
        FeatureSwitch.objects.update_or_create(feature_key="equipment", defaults={"state": FeatureState.HIDDEN})
        _reservation(GuildFactory())
        sources = {entry.source for entry in _get_calendar_context(_request(_signed_in()))["month_events"]}
        assert "reservation" not in sources

    def it_shows_a_class_once_when_its_daily_row_exists_too():
        guild = GuildFactory()
        session = _class(guild, title="Wheel Throwing")
        CalendarEvent.objects.create(
            guild=guild,
            source=CalendarEvent.Source.CLASSES,
            uid=f"local-class-{session.pk}",
            title="Wheel Throwing",
            start_dt=session.starts_at,
            end_dt=session.ends_at,
            fetched_at=timezone.now(),
        )
        entries = [e for e in _get_calendar_context(_request())["month_events"] if e.title == "Wheel Throwing"]
        assert [entry.pk for entry in entries] == [CLASS_PK_OFFSET + session.pk]

    def it_builds_in_the_same_number_of_queries_however_many_of_each():
        viewer = _signed_in()

        def count() -> int:
            with CaptureQueriesContext(connection) as queries:
                _get_calendar_context(_request(viewer))
            return len(queries)

        _seed_one_of_each(GuildFactory())
        one_of_each = count()
        for round_number in range(2):
            _seed_one_of_each(GuildFactory(), suffix=f" {round_number}")
        assert count() == one_of_each


def describe_the_calendar_tab_page():
    def it_draws_each_kinds_icon_and_names_the_kind_under_its_guild(client: Client):
        MembershipPlanFactory()
        client.force_login(_signed_in())
        _seed_one_of_each(GuildFactory(name="Printmaking"))
        html = client.get("/calendar/").content.decode()
        for kind in ("Event", "Class", "Orientation", "Reservation"):
            assert f'class="pl-calendar-grid__chip-kind" role="img" aria-label="{kind}"' in html
            assert f"Printmaking · {kind}" in html

    def it_draws_the_kind_icon_on_a_guild_calendar_too(client: Client):
        # A guild page's calendar is the Calendar filtered to the guild (#512 part 3).
        MembershipPlanFactory()
        client.force_login(_signed_in())
        guild = GuildFactory()
        _class(guild)
        html = client.get(f"/guilds/{guild.pk}/calendar/events/").content.decode()
        assert "Intro to Linocut" in html
        assert "pl-calendar-grid__chip-kind" in html


def describe_calendar_kind():
    def it_names_the_kind_of_every_calendar_event_source():
        for source in CalendarEvent.Source.values:
            assert source in KIND_BY_SOURCE

    def it_reads_a_feed_row_as_an_event_and_a_session_as_a_class():
        assert calendar_kind(CalendarEvent(source=CalendarEvent.Source.GENERAL)) == CalendarKind.EVENT.label
        assert calendar_kind(_Source("classes")) == "Class"
        assert calendar_kind(_Source("reservation")) == "Reservation"


class _Source:
    """A stand in for any calendar entry: the filter reads only ``source``."""

    def __init__(self, source: str) -> None:
        self.source = source

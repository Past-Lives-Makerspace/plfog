"""A guild page's calendar is the Calendar pre-filtered to that guild (#512 part 3)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from django.contrib.auth.models import AnonymousUser, User
from django.test import Client, RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone

from classes.factories import CategoryFactory, ClassOfferingFactory, ClassSessionFactory
from classes.models import ClassOffering
from core.features import FeatureState
from core.models import FeatureSwitch
from hub.views import _get_calendar_context
from membership.models import CalendarEvent, OrientationBooking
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

GUILDS_HOST = "guilds.pastlives.space"
GUILDS_SETTINGS = dict(
    ALLOWED_HOSTS=[GUILDS_HOST, "testserver"],
    GUILDS_HOSTS=[GUILDS_HOST],
    GUILDS_BASE_URL=f"https://{GUILDS_HOST}",
    MEMBER_BASE_URL="https://members.pastlives.space",
)


def _soon(days: int = 1) -> Any:
    return timezone.now() + timedelta(days=days)


def _equipment(state: str = FeatureState.ON) -> None:
    FeatureSwitch.objects.update_or_create(feature_key="equipment", defaults={"state": state})


def _seed(guild: Any, name: str) -> None:
    """One of each kind for ``guild``, plus an open orientation time nobody booked."""
    CommunityEventFactory(guild=guild, title=f"{name} Social", starts_at=_soon(), ends_at=_soon() + timedelta(hours=2))
    offering = ClassOfferingFactory(
        category=CategoryFactory(guild=guild), status=ClassOffering.Status.PUBLISHED, title=f"{name} Class"
    )
    ClassSessionFactory(class_offering=offering, starts_at=_soon(2), ends_at=_soon(2) + timedelta(hours=2))
    otype = OrientationTypeFactory(guild=guild, name=f"{name} Orientation")
    booked = OrientationSlotFactory(guild=guild, orientation_type=otype, starts_at=_soon(3))
    OrientationBookingFactory(slot=booked, status=OrientationBooking.Status.CONFIRMED)
    OrientationSlotFactory(guild=guild, orientation_type=OrientationTypeFactory(guild=guild, name=f"{name} Open Time"))
    member = MemberFactory(full_legal_name="Dana Rivers", preferred_name="")
    EquipmentReservationFactory(equipment=EquipmentFactory(name=f"{name} press", guild=guild), member=member)


def _request(user: Any = None) -> Any:
    request = RequestFactory().get("/")
    request.user = user if user is not None else AnonymousUser()
    return request


def _titles(guild: Any, user: Any = None) -> set[str]:
    return {entry.title for entry in _get_calendar_context(_request(user), guild=guild)["month_events"]}


def describe_a_guild_pages_calendar():
    def it_shows_its_own_four_kinds_and_no_other_guilds():
        _equipment()
        printmaking, ceramics = GuildFactory(name="Printmaking"), GuildFactory(name="Ceramics")
        _seed(printmaking, "Print")
        _seed(ceramics, "Clay")
        viewer = User.objects.create_user(username="viewer", password="pw")
        print_mine = {"Print Social", "Print Class", "Print Orientation", "Print press · Dana R."}
        clay_mine = {"Clay Social", "Clay Class", "Clay Orientation", "Clay press · Dana R."}
        assert _titles(printmaking, viewer) == print_mine
        assert _titles(ceramics, viewer) == clay_mine

    def it_leaves_out_reservations_while_equipment_is_off():
        _equipment(FeatureState.HIDDEN)
        guild = GuildFactory(name="Printmaking")
        _seed(guild, "Print")
        assert "Print press · Reserved" not in _titles(guild)
        assert {"Print Social", "Print Class", "Print Orientation"} <= _titles(guild)

    def it_shows_a_class_once_though_the_daily_sync_also_stored_it():
        guild = GuildFactory(name="Printmaking")
        offering = ClassOfferingFactory(
            category=CategoryFactory(guild=guild), status=ClassOffering.Status.PUBLISHED, title="Intro to Linocut"
        )
        session = ClassSessionFactory(
            class_offering=offering, starts_at=_soon(2), ends_at=_soon(2) + timedelta(hours=2)
        )
        CalendarEvent.objects.create(
            guild=guild,
            source=CalendarEvent.Source.CLASSES,
            uid=f"class-session-{session.pk}",
            title="Intro to Linocut",
            start_dt=session.starts_at,
            end_dt=session.ends_at,
            fetched_at=timezone.now(),
        )
        month = _get_calendar_context(_request(), guild=guild)["month_events"]
        assert [entry.title for entry in month].count("Intro to Linocut") == 1

    def it_names_no_reserver_to_a_signed_out_visitor_on_the_guilds_site(client: Client):
        _equipment()
        guild = GuildFactory(name="Printmaking")
        _seed(guild, "Print")
        with override_settings(**GUILDS_SETTINGS):
            html = client.get(f"/guilds/{guild.slug}/", HTTP_HOST=GUILDS_HOST).content.decode()
        assert "Print press · Reserved" in html
        assert "Dana R." not in html


def describe_its_chip_row():
    def it_fixes_whose_to_the_guild_and_links_the_whole_calendar(client: Client):
        MembershipPlanFactory()
        client.force_login(User.objects.create_user(username="member", password="pw"))
        guild = GuildFactory(name="Printmaking")
        other = GuildFactory(name="Ceramics")
        _seed(other, "Clay")
        html = client.get(reverse("hub_guild_detail", args=[guild.slug])).content.decode()
        whose = html.split('aria-label="Whose"', 1)[1].split('aria-label="What"', 1)[0]
        assert "pl-calendar-filter--fixed" in whose
        assert "Printmaking" in whose
        assert "Ceramics" not in whose
        assert "toggleFilter(" not in whose
        assert f'href="{reverse("hub_community_calendar")}"' in whose
        assert 'data-guidance-target="guild.calendar-tab"' in html

    def it_links_the_calendar_on_the_members_site_from_the_guilds_site(client: Client):
        guild = GuildFactory(name="Printmaking")
        with override_settings(**GUILDS_SETTINGS):
            html = client.get(f"/guilds/{guild.slug}/", HTTP_HOST=GUILDS_HOST).content.decode()
        assert f'href="https://members.pastlives.space{reverse("hub_community_calendar")}" hx-boost="false"' in html

    def it_filters_each_item_by_its_guild_and_its_kind(client: Client):
        guild = GuildFactory(name="Printmaking")
        _seed(guild, "Print")
        html = client.get(reverse("hub_guild_calendar_events", args=[guild.pk])).content.decode()
        for kind in ("event", "class", "orientation"):
            assert f"isActive('{guild.pk}', '{kind}')" in html

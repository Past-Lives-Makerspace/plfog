"""BDD specs for CommunityEvent on the calendar: inclusion in both calendar branches,
monthly occurrence expansion, source-filter visibility wiring, and the .ics export."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.test import Client, RequestFactory
from django.urls import reverse
from django.utils import timezone

from hub.calendar_entries import EVENT_PK_OFFSET, community_event_entries, upcoming_calendar_events
from hub.views import _get_calendar_context
from membership.models import CommunityEvent
from tests.membership.factories import CommunityEventFactory, GuildFactory, MembershipPlanFactory

if TYPE_CHECKING:
    from core.models import CalendarFeed

pytestmark = pytest.mark.django_db


def _calendar_request() -> object:
    """A GET as the middleware hands it over: every request carries a user, signed out here."""
    from django.contrib.auth.models import AnonymousUser

    request = RequestFactory().get("/")
    request.user = AnonymousUser()
    return request


def _aware(y: int, m: int, d: int, hour: int = 12) -> datetime:
    return timezone.make_aware(datetime(y, m, d, hour, 0))


def _login(client: Client, username: str) -> User:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, email=f"{username}@example.com", password="pass")
    client.login(username=username, password="pass")
    return user


def _community_entries(ctx: dict) -> list:
    return [e for e in ctx["month_events"] if getattr(e, "source", "") == "community"]


def _map_public_feed() -> CalendarFeed:
    """Configure the public Google calendar id and a CalendarFeed mirroring it."""
    from core.models import CalendarFeed, SiteConfiguration

    config = SiteConfiguration.load()
    config.public_google_calendar_id = "public@group.calendar.google.com"
    config.save()
    return CalendarFeed.objects.create(
        name="Public Calendar",
        ical_url="https://calendar.google.com/calendar/ical/public%40group.calendar.google.com/public/basic.ics",
        color="#6fd880",
    )


def _map_member_feed() -> CalendarFeed:
    """Configure the member Google calendar id and a CalendarFeed mirroring it."""
    from core.models import CalendarFeed, SiteConfiguration

    config = SiteConfiguration.load()
    config.member_google_calendar_id = "member@group.calendar.google.com"
    config.save()
    return CalendarFeed.objects.create(
        name="Member Calendar",
        ical_url="https://calendar.google.com/calendar/ical/member%40group.calendar.google.com/public/basic.ics",
        color="#eeb44b",
    )


def _filters_block(content: bytes) -> bytes:
    """The rendered legend/filter chip block. Assertions scope here because the
    changelog modal (rendered on every page) contains 'Community events' in old
    entry titles and would trip page-wide negative assertions."""
    match = re.search(rb'<div class="pl-calendar-filters".*?</div>', content, re.S)
    assert match is not None, "filters block not found in response"
    return match.group()


def _calendar_tab_chip_row(content: bytes) -> bytes:
    """The Calendar tab's Whose, What and Google chip groups (#512), up to the grid."""
    return content.split(b"pl-calendar-filters--grouped", 1)[1].split(b"pl-calendar-events-area", 1)[0]


def describe_calendar_inclusion():
    def it_includes_an_in_window_event_on_the_community_calendar():
        now = timezone.now()
        CommunityEventFactory(
            community=True,
            title="In-window Potluck",
            starts_at=now + timedelta(days=5),
            ends_at=now + timedelta(days=5, hours=2),
        )
        ctx = _get_calendar_context(_calendar_request())
        titles = [e.title for e in _community_entries(ctx)]
        assert "In-window Potluck" in titles

    def it_includes_a_guild_event_on_that_guilds_calendar_only():
        now = timezone.now()
        guild_a = GuildFactory()
        guild_b = GuildFactory()
        CommunityEventFactory(
            guild=guild_a, title="A event", starts_at=now + timedelta(days=4), ends_at=now + timedelta(days=4, hours=2)
        )
        CommunityEventFactory(
            guild=guild_b, title="B event", starts_at=now + timedelta(days=4), ends_at=now + timedelta(days=4, hours=2)
        )
        ctx_a = _get_calendar_context(_calendar_request(), guild=guild_a)
        titles = [e.title for e in _community_entries(ctx_a)]
        assert "A event" in titles
        assert "B event" not in titles


def describe_monthly_expansion():
    def it_expands_a_past_anchored_series_across_a_multi_month_window():
        # Anchored years before the window — a plain BETWEEN filter would drop it.
        CommunityEventFactory(
            recurrence=CommunityEvent.Recurrence.MONTHLY,
            starts_at=_aware(2020, 1, 11, 18),  # 2nd Saturday
            ends_at=_aware(2020, 1, 11, 20),
        )
        entries = community_event_entries(date(2026, 8, 1), date(2026, 10, 31))
        assert len(entries) == 3  # one per month
        pks = [e.pk for e in entries]
        assert len(set(pks)) == 3  # distinct synthetic pks (no collision)
        assert all(pk >= EVENT_PK_OFFSET for pk in pks)

    def it_links_each_date_to_the_event_page_on_that_date():
        # The page and its Add to calendar speak about the date a member clicked.
        event = CommunityEventFactory(
            recurrence=CommunityEvent.Recurrence.MONTHLY,
            starts_at=_aware(2020, 1, 11, 18),  # 2nd Saturday
            ends_at=_aware(2020, 1, 11, 20),
        )
        entries = community_event_entries(date(2026, 8, 1), date(2026, 10, 31))
        assert [e.url for e in entries] == [
            f"{event.public_url}?date=2026-08-08",
            f"{event.public_url}?date=2026-09-12",
            f"{event.public_url}?date=2026-10-10",
        ]

    def it_uses_the_event_pk_offset_so_it_never_collides():
        now = timezone.now()
        event = CommunityEventFactory(
            community=True, starts_at=now + timedelta(days=3), ends_at=now + timedelta(days=3, hours=1)
        )
        entries = community_event_entries((now - timedelta(days=1)).date(), (now + timedelta(days=10)).date())
        assert entries[0].pk == EVENT_PK_OFFSET + event.pk * 100


def describe_video_url_on_calendar_entries():
    def it_populates_video_url_from_the_community_event():
        now = timezone.now()
        CommunityEventFactory(
            community=True,
            title="Online Potluck",
            video_url="https://meet.google.com/abc-defg-hij",
            starts_at=now + timedelta(days=3),
            ends_at=now + timedelta(days=3, hours=1),
        )
        entries = community_event_entries((now - timedelta(days=1)).date(), (now + timedelta(days=10)).date())
        entry = next(e for e in entries if e.title == "Online Potluck")
        assert entry.video_url == "https://meet.google.com/abc-defg-hij"

    def it_leaves_video_url_blank_when_the_event_has_none():
        now = timezone.now()
        CommunityEventFactory(
            community=True,
            title="In Person Potluck",
            starts_at=now + timedelta(days=3),
            ends_at=now + timedelta(days=3, hours=1),
        )
        entries = community_event_entries((now - timedelta(days=1)).date(), (now + timedelta(days=10)).date())
        entry = next(e for e in entries if e.title == "In Person Potluck")
        assert entry.video_url == ""


def describe_feed_key_mapping():
    def it_stamps_site_wide_entries_with_the_feed_key_for_their_google_target():
        feed = _map_public_feed()
        now = timezone.now()
        CommunityEventFactory(
            community=True,
            title="Potluck",
            starts_at=now + timedelta(days=3),
            ends_at=now + timedelta(days=3, hours=2),
            google_calendar_target=CommunityEvent.GoogleCalendarTarget.PUBLIC,
        )
        entries = community_event_entries((now - timedelta(days=1)).date(), (now + timedelta(days=10)).date())
        entry = next(e for e in entries if e.title == "Potluck")
        assert entry.feed_key == f"feed-{feed.pk}"
        assert entry.source_key == f"feed-{feed.pk}"

    def it_keeps_guild_scoped_entries_on_the_community_key():
        _map_public_feed()
        now = timezone.now()
        guild = GuildFactory()
        CommunityEventFactory(
            guild=guild,
            title="Guild Meeting",
            starts_at=now + timedelta(days=3),
            ends_at=now + timedelta(days=3, hours=2),
            google_calendar_target=CommunityEvent.GoogleCalendarTarget.PUBLIC,
        )
        entries = community_event_entries(
            (now - timedelta(days=1)).date(), (now + timedelta(days=10)).date(), guild=guild
        )
        entry = next(e for e in entries if e.title == "Guild Meeting")
        assert entry.feed_key == ""
        assert entry.source_key == "community"

    def it_falls_back_to_community_when_the_target_has_no_matching_feed():
        now = timezone.now()
        CommunityEventFactory(
            community=True,
            title="Unmapped Mixer",
            starts_at=now + timedelta(days=3),
            ends_at=now + timedelta(days=3, hours=2),
        )
        entries = community_event_entries((now - timedelta(days=1)).date(), (now + timedelta(days=10)).date())
        entry = next(e for e in entries if e.title == "Unmapped Mixer")
        assert entry.feed_key == ""
        assert entry.source_key == "community"

    def describe_events_tab():
        def it_stamps_a_public_target_event_with_the_public_feed_key():
            feed = _map_public_feed()
            now = timezone.now()
            CommunityEventFactory(
                community=True,
                title="Tab Potluck",
                starts_at=now + timedelta(days=3),
                ends_at=now + timedelta(days=3, hours=2),
                google_calendar_target=CommunityEvent.GoogleCalendarTarget.PUBLIC,
            )
            entry = next(e for e in upcoming_calendar_events() if e.title == "Tab Potluck")
            assert entry.feed_key == f"feed-{feed.pk}"
            assert entry.source_key == f"feed-{feed.pk}"

        def it_stamps_a_member_target_event_with_the_member_feed_key():
            member_feed = _map_member_feed()
            public_feed = _map_public_feed()
            now = timezone.now()
            CommunityEventFactory(
                community=True,
                title="Members Night",
                starts_at=now + timedelta(days=3),
                ends_at=now + timedelta(days=3, hours=2),
                google_calendar_target=CommunityEvent.GoogleCalendarTarget.MEMBER,
            )
            entry = next(e for e in upcoming_calendar_events() if e.title == "Members Night")
            assert entry.feed_key == f"feed-{member_feed.pk}"
            assert entry.feed_key != f"feed-{public_feed.pk}"

        def it_leaves_an_unmapped_event_on_the_community_key():
            now = timezone.now()
            CommunityEventFactory(
                community=True,
                title="Tab Mixer",
                starts_at=now + timedelta(days=3),
                ends_at=now + timedelta(days=3, hours=2),
            )
            entry = next(e for e in upcoming_calendar_events() if e.title == "Tab Mixer")
            assert entry.feed_key == ""
            assert entry.source_key == "community"

        def it_lists_tonights_date_after_five_in_the_evening():
            # 6:30 PM Saturday in Portland is Sunday in UTC; tonight's date is still on.
            CommunityEventFactory(
                community=True,
                title="Saturday Night",
                recurrence=CommunityEvent.Recurrence.WEEKLY,
                starts_at=_aware(2026, 9, 5, 18),
                ends_at=_aware(2026, 9, 5, 21),
            )
            evening = timezone.make_aware(datetime(2026, 10, 3, 18, 30))
            with patch("django.utils.timezone.now", return_value=evening):
                entry = next(e for e in upcoming_calendar_events() if e.title == "Saturday Night")
            assert timezone.localdate(entry.start_dt) == date(2026, 10, 3)
            assert entry.url.endswith("?date=2026-10-03")

        def it_links_a_series_to_the_date_it_lists():
            event = CommunityEventFactory(
                community=True,
                title="Tab Series",
                recurrence=CommunityEvent.Recurrence.WEEKLY,
                starts_at=_aware(2020, 1, 11, 18),
                ends_at=_aware(2020, 1, 11, 20),
            )
            entry = next(e for e in upcoming_calendar_events() if e.title == "Tab Series")
            assert entry.url == f"{event.public_url}?date={timezone.localdate(entry.start_dt).isoformat()}"
            assert entry.start_dt == event.next_occurrence_start()


def describe_legend_fallback():
    def it_flags_the_window_when_an_unmapped_event_is_present():
        now = timezone.now()
        CommunityEventFactory(
            community=True,
            title="Unmapped Mixer",
            starts_at=now + timedelta(days=3),
            ends_at=now + timedelta(days=3, hours=2),
        )
        ctx = _get_calendar_context(_calendar_request())
        assert ctx["has_unmapped_events"] is True

    def it_does_not_flag_the_window_when_every_event_maps_to_a_feed():
        _map_public_feed()
        now = timezone.now()
        CommunityEventFactory(
            community=True,
            title="Mapped Potluck",
            starts_at=now + timedelta(days=3),
            ends_at=now + timedelta(days=3, hours=2),
            google_calendar_target=CommunityEvent.GoogleCalendarTarget.PUBLIC,
        )
        ctx = _get_calendar_context(_calendar_request())
        assert ctx["has_unmapped_events"] is False

    def it_does_not_flag_an_empty_window():
        ctx = _get_calendar_context(_calendar_request())
        assert ctx["has_unmapped_events"] is False


def describe_visibility_wiring():
    def it_files_an_unmapped_event_under_makerspace_and_events(client: Client):
        _login(client, "vis1")
        now = timezone.now()
        CommunityEventFactory(
            community=True,
            title="Open Mic",
            starts_at=now + timedelta(days=3),
            ends_at=now + timedelta(days=3, hours=2),
        )
        resp = client.get(reverse("hub_community_calendar"))
        filters = _calendar_tab_chip_row(resp.content)
        # The Whose and What groups (#512) cover it, so the old "Events" fallback chip is gone.
        assert b"toggleFilter('makerspace')" in filters
        assert b"toggleFilter('event')" in filters
        assert b"toggleFilter('community')" not in filters

    def it_renders_no_community_chip_when_every_event_maps_to_a_feed(client: Client):
        _login(client, "vis3")
        feed = _map_public_feed()
        now = timezone.now()
        CommunityEventFactory(
            community=True,
            title="Mapped Potluck",
            starts_at=now + timedelta(days=3),
            ends_at=now + timedelta(days=3, hours=2),
            google_calendar_target=CommunityEvent.GoogleCalendarTarget.PUBLIC,
        )
        resp = client.get(reverse("hub_community_calendar"))
        filters = _calendar_tab_chip_row(resp.content)
        assert b"toggleFilter('community')" not in filters
        assert f"toggleFilter('feed-{feed.pk}')".encode() in filters  # the event also toggles with the feed chip
        assert b"Public Calendar" in filters

    def it_wires_the_community_source_on_a_guild_calendar(client: Client):
        _login(client, "vis2")
        guild = GuildFactory()
        resp = client.get(reverse("hub_guild_detail", args=[guild.slug]))
        filters = _filters_block(resp.content)
        assert b"toggleFilter('community')" in filters
        assert b"Events" in filters
        assert b"Community events" not in filters


def describe_ics_export():
    def it_emits_a_timed_vevent_for_a_community_event(client: Client):
        _login(client, "ics1")
        now = timezone.now()
        CommunityEventFactory(
            community=True,
            title="Potluck",
            location="Common Area",
            description="Bring a dish.",
            starts_at=now + timedelta(days=3),
            ends_at=now + timedelta(days=3, hours=2),
        )
        event = CommunityEvent.objects.get(title="Potluck")
        resp = client.get(reverse("hub_calendar_export_ics"))
        body = resp.content.decode()
        assert f"UID:community-{event.pk}@pastlives" in body
        assert "SUMMARY:Potluck" in body
        assert "DTSTART;TZID=America/Los_Angeles:" in body
        assert "DTEND;TZID=America/Los_Angeles:" in body
        assert body.count("BEGIN:VTIMEZONE") == 1
        assert "LOCATION:Common Area" in body
        assert "RRULE" not in body.split("END:VTIMEZONE")[1]  # non-recurring → no RRULE

    def it_emits_one_rrule_vevent_for_a_monthly_event(client: Client):
        _login(client, "ics2")
        CommunityEventFactory(
            community=True,
            title="Monthly Potluck",
            recurrence=CommunityEvent.Recurrence.MONTHLY,
            starts_at=_aware(2026, 7, 11, 18),  # 2nd Saturday
            ends_at=_aware(2026, 7, 11, 20),
        )
        resp = client.get(reverse("hub_calendar_export_ics"))
        body = resp.content.decode()
        assert body.count("RRULE:FREQ=MONTHLY;BYDAY=2SA") == 1
        # One VEVENT for the whole series, not per-occurrence.
        assert body.count("UID:community-") == 1


def _class_event(guild, *, days: int = 5):
    """A bookable class session filed under ``guild`` (or no guild) whose start falls in-window.

    The Calendar tab builds classes from their sessions (#512), not the daily materialized rows.
    """
    from classes.factories import CategoryFactory, ClassOfferingFactory, ClassSessionFactory
    from classes.models import ClassOffering

    start = timezone.now() + timedelta(days=days)
    offering = ClassOfferingFactory(
        category=CategoryFactory(guild=guild), status=ClassOffering.Status.PUBLISHED, title="Intro to Welding"
    )
    return ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + timedelta(hours=2))


def describe_guild_colored_classes():
    """§5-6: a class inherits its guild's calendar color + legend toggle; orientation/
    community keep their own color, and a community-only guild earns no dead toggle."""

    def it_adds_the_color_of_a_guild_that_only_has_class_events():
        guild = GuildFactory(calendar_url="", calendar_color="#C41E3A")
        _class_event(guild)
        ctx = _get_calendar_context(_calendar_request())
        assert ctx["source_colors"][str(guild.pk)] == "#C41E3A"

    def it_lists_a_class_only_guild_in_legend_guilds():
        guild = GuildFactory(calendar_url="")
        _class_event(guild)
        ctx = _get_calendar_context(_calendar_request())
        assert guild in ctx["legend_guilds"]

    def it_lists_a_guild_that_only_has_a_community_event():
        now = timezone.now()
        guild = GuildFactory(calendar_url="", calendar_color="#8b5cf6")
        CommunityEventFactory(
            guild=guild,
            title="Guild Social",
            starts_at=now + timedelta(days=5),
            ends_at=now + timedelta(days=5, hours=2),
        )
        ctx = _get_calendar_context(_calendar_request())
        # A guild's own event earns and toggles with its Whose chip (#512 part 2).
        assert "Guild Social" in [getattr(e, "title", "") for e in ctx["month_events"]]
        assert guild in ctx["legend_guilds"]
        assert ctx["source_colors"][str(guild.pk)] == "#8b5cf6"

    def it_flags_has_ungrouped_classes_for_a_class_with_no_guild():
        _class_event(None)
        ctx = _get_calendar_context(_calendar_request())
        assert ctx["has_ungrouped_classes"] is True

    def it_is_false_when_every_class_has_a_guild():
        guild = GuildFactory(calendar_url="")
        _class_event(guild)
        ctx = _get_calendar_context(_calendar_request())
        assert ctx["has_ungrouped_classes"] is False

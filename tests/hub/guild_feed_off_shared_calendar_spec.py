"""A guild's linked Google Calendar stays on its guild page, off the shared calendar and #calendar (#1719).

Each ``describe_`` is one acceptance criterion. Every spec seeds the same pair: a guild feed row
(``source=guild``) and a general feed row, so a pass proves the guild row is the one left out and
the shared calendar still carries everything else.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import httpx
import pytest
import respx
from django.contrib.auth.models import AnonymousUser, User
from django.test import Client, RequestFactory
from django.urls import reverse
from django.utils import timezone

from core.models import SiteConfiguration
from hub import discord_calendar_posts as dcp
from hub.views import _get_calendar_context
from membership.models import CalendarEvent, Guild
from tests.membership.factories import GuildFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db

GUILD_TITLE = "Date with sam the dryad"
GENERAL_TITLE = "Open Forge"
CHANNEL_ID = "1309624926893768854"
_MESSAGES_URL = f"https://discord.com/api/v10/channels/{CHANNEL_ID}/messages"


def _row(title: str, source: str, *, guild: Guild | None = None, days: int = 2) -> CalendarEvent:
    now = timezone.now()
    return CalendarEvent.objects.create(
        guild=guild,
        source=source,
        uid=f"uid-{title}",
        title=title,
        start_dt=now + timedelta(days=days),
        end_dt=now + timedelta(days=days, hours=2),
        fetched_at=now,
    )


def _seed() -> tuple[Guild, CalendarEvent, CalendarEvent]:
    """A guild with a linked calendar and one feed row, beside one general feed row."""
    guild = GuildFactory(name="Gardeners", calendar_url="https://example.com/gardeners.ics")
    guild_row = _row(GUILD_TITLE, CalendarEvent.Source.GUILD, guild=guild)
    general_row = _row(GENERAL_TITLE, CalendarEvent.Source.GENERAL)
    return guild, guild_row, general_row


def _request() -> Any:
    request = RequestFactory().get("/")
    request.user = AnonymousUser()
    return request


def _login(client: Client) -> None:
    MembershipPlanFactory()
    User.objects.create_user(username="cal1719", password="pass")
    client.login(username="cal1719", password="pass")


def describe_the_community_calendar_grid():
    def it_shows_no_guild_feed_event(client: Client):
        _seed()
        titles = {e.title for e in _get_calendar_context(_request())["month_events"]}
        assert GENERAL_TITLE in titles
        assert GUILD_TITLE not in titles

        _login(client)
        html = client.get(reverse("hub_community_calendar")).content.decode()
        assert GENERAL_TITLE in html
        assert GUILD_TITLE not in html


def describe_the_community_calendar_events_tab():
    def it_lists_no_guild_feed_event(client: Client):
        _seed()
        _login(client)
        resp = client.get(reverse("hub_community_calendar"))
        titles = [e.title for e in resp.context["events_page_obj"]]
        assert GENERAL_TITLE in titles
        assert GUILD_TITLE not in titles


def describe_the_weekly_calendar_digest():
    def it_lists_no_guild_feed_event():
        _seed()
        [embed] = dcp.build_weekly_digest_embeds(timezone.now())
        assert GENERAL_TITLE in embed["description"]
        assert GUILD_TITLE not in embed["description"]


def describe_the_new_event_announcer():
    @respx.mock
    def it_never_posts_or_stamps_a_guild_feed_event(settings):
        settings.DISCORD_BOT_TOKEN = "tok"
        route = respx.post(_MESSAGES_URL).mock(return_value=httpx.Response(200, json={"id": "msg1"}))
        config = SiteConfiguration.load()
        config.discord_calendar_posts_enabled = True
        config.discord_calendar_channel_id = CHANNEL_ID
        config.save(update_fields=["discord_calendar_posts_enabled", "discord_calendar_channel_id"])
        _, guild_row, general_row = _seed()

        assert dcp.announce_new_events() == 1
        posted = [e["title"] for call in route.calls for e in json.loads(call.request.content)["embeds"]]
        assert posted == [GENERAL_TITLE]
        guild_row.refresh_from_db()
        general_row.refresh_from_db()
        assert guild_row.channel_announced_at is None
        assert general_row.channel_announced_at is not None


def describe_the_combined_ics_export():
    def it_carries_no_guild_feed_event(client: Client):
        _seed()
        _login(client)
        content = client.get(reverse("hub_calendar_export_ics")).content.decode()
        assert f"SUMMARY:{GENERAL_TITLE}" in content
        assert GUILD_TITLE not in content


def describe_a_guilds_own_calendar_tab():
    def it_still_shows_its_feed_events():
        guild, _, _ = _seed()
        titles = {e.title for e in _get_calendar_context(_request(), guild=guild)["month_events"]}
        assert GUILD_TITLE in titles
        assert GENERAL_TITLE not in titles


def describe_on_shared_calendar():
    def it_keeps_every_source_but_a_guild_feed():
        _seed()
        _row("Intro to Welding", CalendarEvent.Source.CLASSES)
        titles = set(CalendarEvent.objects.on_shared_calendar().values_list("title", flat=True))
        assert titles == {GENERAL_TITLE, "Intro to Welding"}

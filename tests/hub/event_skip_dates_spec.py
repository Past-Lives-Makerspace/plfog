"""BDD specs for the composer's Skipped Dates card (#1760): who sees it, what Skip, Skip a Stretch and
Restore save, who may post them, and that its forms never nest inside the composer's own."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from membership.models import AdminCapability, CommunityEvent, CommunityEventSkip, Member
from tests.membership.factories import CommunityEventFactory, GuildFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db


def _user(username: str, *, fog_role: str = Member.FogRole.MEMBER) -> User:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="pass")
    user.member.fog_role = fog_role
    user.member.save(update_fields=["fog_role"])
    user.member.sync_user_permissions()
    return user


def _weekly(**fields: object) -> CommunityEvent:
    """A weekly 6 PM series whose first date is a week from today, so every date on the card is ahead."""
    first = timezone.localdate() + timedelta(days=7)
    start = timezone.make_aware(datetime(first.year, first.month, first.day, 18, 0))
    return CommunityEventFactory(
        recurrence=CommunityEvent.Recurrence.WEEKLY, starts_at=start, ends_at=start + timedelta(hours=2), **fields
    )


def _first_date(event: CommunityEvent) -> date:
    return timezone.localdate(event.starts_at)


def _lead_with_series(client: Client) -> tuple[CommunityEvent, str, str]:
    """A signed in guild lead, their guild's weekly series, its composer URL and its skip URL."""
    user = _user("lead")
    guild = GuildFactory(guild_lead=user.member)
    event = _weekly(guild=guild)
    client.login(username="lead", password="pass")
    return (
        event,
        reverse("hub_guild_event_edit", args=[guild.pk, event.pk]),
        reverse("hub_guild_event_skip_dates", args=[guild.pk, event.pk]),
    )


@pytest.fixture(autouse=True)
def _no_remote_pushes():
    with (
        patch.object(CommunityEvent, "push_to_google") as google,
        patch.object(CommunityEvent, "push_to_discord") as discord,
    ):
        yield google, discord


def describe_the_card():
    def it_lists_the_next_twelve_dates_on_a_saved_repeating_event(client: Client):
        event, composer, skip_url = _lead_with_series(client)
        html = client.get(composer).content.decode()
        assert "data-event-skipped-dates" in html
        assert ">Skipped Dates<" in html
        assert html.count("data-skip-date=") == 12
        assert f'action="{skip_url}"' in html
        assert f'data-skip-date="{_first_date(event).isoformat()}"' in html

    def it_never_nests_a_form_inside_the_composers_own(client: Client):
        _event, composer, _skip_url = _lead_with_series(client)
        html = client.get(composer).content.decode()
        opened = html.index('<form method="post" class="hub-form"')
        composer_form = html[opened : html.index("</form>", opened)]
        assert "<form" not in composer_form[1:]
        assert 'form="event-skip-date-1"' in composer_form
        assert 'form="event-skip-stretch"' in composer_form
        assert html.index('id="event-skip-date-1"') > opened + len(composer_form)

    def it_marks_a_skipped_date_skipped_with_restore(client: Client):
        event, composer, _skip_url = _lead_with_series(client)
        CommunityEventSkip.objects.create(event=event, date=_first_date(event))
        html = client.get(composer).content.decode()
        row = re.search(r'data-skip-date="[^"]+">.*?</div>\s*</div>', html, re.S)
        assert row is not None
        assert "data-skipped-pill" in row.group(0)
        assert ">Restore<" in row.group(0)
        assert html.count("data-skipped-pill") == 1
        assert 'name="action" value="restore"' in html

    def it_shows_on_the_calendars_composer(client: Client):
        _user("admin", fog_role=Member.FogRole.ADMIN)
        event = _weekly(guild=None, event_type=CommunityEvent.EventType.COMMUNITY)
        client.login(username="admin", password="pass")
        html = client.get(reverse("hub_event_edit", args=[event.pk])).content.decode()
        assert f'action="{reverse("hub_event_skip_dates", args=[event.pk])}"' in html

    def it_shows_no_card_for_a_one_off(client: Client):
        user = _user("lead")
        guild = GuildFactory(guild_lead=user.member)
        event = CommunityEventFactory(guild=guild)
        client.login(username="lead", password="pass")
        html = client.get(reverse("hub_guild_event_edit", args=[guild.pk, event.pk])).content.decode()
        assert "data-event-skipped-dates" not in html

    def it_shows_no_card_on_an_event_not_saved_yet(client: Client):
        user = _user("lead")
        guild = GuildFactory(guild_lead=user.member)
        client.login(username="lead", password="pass")
        assert (
            "data-event-skipped-dates"
            not in client.get(reverse("hub_guild_event_add", args=[guild.pk]), follow=True).content.decode()
        )


def describe_skipping():
    def it_skips_one_date_at_once_and_goes_back_to_the_composer(client: Client, _no_remote_pushes):
        event, composer, skip_url = _lead_with_series(client)
        on = _first_date(event)
        resp = client.post(skip_url, {"action": "skip", "first": on.isoformat()})
        assert resp.status_code == 302
        assert resp["Location"] == composer
        assert list(CommunityEventSkip.objects.values_list("date", flat=True)) == [on]
        google, discord = _no_remote_pushes
        google.assert_called_once()
        discord.assert_called_once()
        assert b"Skipped " in client.get(composer).content

    def it_skips_a_stretch_in_one_action(client: Client):
        event, _composer, skip_url = _lead_with_series(client)
        first = _first_date(event)
        client.post(
            skip_url, {"action": "skip", "first": first.isoformat(), "last": (first + timedelta(days=20)).isoformat()}
        )
        assert CommunityEventSkip.objects.filter(event=event).count() == 3

    def it_says_when_a_stretch_holds_no_date(client: Client):
        event, composer, skip_url = _lead_with_series(client)
        first = _first_date(event) + timedelta(days=1)
        client.post(
            skip_url, {"action": "skip", "first": first.isoformat(), "last": (first + timedelta(days=2)).isoformat()}
        )
        assert not CommunityEventSkip.objects.exists()
        assert b"No dates of this event to skip in that stretch." in client.get(composer).content

    def it_says_when_one_date_is_not_a_date_of_the_event(client: Client):
        event, composer, skip_url = _lead_with_series(client)
        client.post(skip_url, {"action": "skip", "first": (_first_date(event) + timedelta(days=1)).isoformat()})
        assert b"is not a date of this event, or is skipped already." in client.get(composer).content

    def it_counts_a_single_date_stretch_as_one(client: Client):
        event, composer, skip_url = _lead_with_series(client)
        on = _first_date(event)
        client.post(skip_url, {"action": "skip", "first": on.isoformat(), "last": (on + timedelta(days=1)).isoformat()})
        assert b"Skipped 1 date." in client.get(composer).content


def describe_restoring():
    def it_restores_a_skipped_date(client: Client, _no_remote_pushes):
        event, composer, skip_url = _lead_with_series(client)
        on = _first_date(event)
        CommunityEventSkip.objects.create(event=event, date=on)
        client.post(skip_url, {"action": "restore", "first": on.isoformat()})
        assert not CommunityEventSkip.objects.exists()
        assert b"Restored " in client.get(composer).content
        _no_remote_pushes[1].assert_called_once()

    def it_says_when_the_date_was_not_skipped(client: Client):
        event, composer, skip_url = _lead_with_series(client)
        client.post(skip_url, {"action": "restore", "first": _first_date(event).isoformat()})
        assert b"was not skipped." in client.get(composer).content


def describe_refusals():
    @pytest.mark.parametrize(
        ("days_from_first", "last_offset", "message"),
        [
            (-30, None, b"Pick dates from today on."),
            (0, -7, b"The last date comes before the first."),
            (0, 400, b"Skip up to a year of dates at a time."),
        ],
    )
    def it_refuses_a_stretch_it_cannot_take(
        client: Client, days_from_first: int, last_offset: int | None, message: bytes
    ):
        event, composer, skip_url = _lead_with_series(client)
        first = _first_date(event) + timedelta(days=days_from_first)
        data = {"action": "skip", "first": first.isoformat()}
        if last_offset is not None:
            data["last"] = (first + timedelta(days=last_offset)).isoformat()
        assert client.post(skip_url, data).status_code == 302
        assert not CommunityEventSkip.objects.exists()
        assert message in client.get(composer).content

    def it_refuses_a_post_with_no_date(client: Client):
        _event, composer, skip_url = _lead_with_series(client)
        client.post(skip_url, {"action": "skip"})
        assert b"This field is required." in client.get(composer).content

    def it_refuses_a_one_off(client: Client):
        user = _user("lead")
        guild = GuildFactory(guild_lead=user.member)
        event = CommunityEventFactory(guild=guild)
        client.login(username="lead", password="pass")
        url = reverse("hub_guild_event_skip_dates", args=[guild.pk, event.pk])
        client.post(url, {"action": "skip", "first": _first_date(event).isoformat()})
        assert not CommunityEventSkip.objects.exists()
        assert (
            b"Only a repeating event has dates to skip."
            in client.get(reverse("hub_guild_event_edit", args=[guild.pk, event.pk])).content
        )


def describe_who_may_post():
    def it_is_403_for_a_member_who_cannot_edit_the_event(client: Client):
        event = _weekly()
        _user("someone")
        client.login(username="someone", password="pass")
        data = {"action": "skip", "first": _first_date(event).isoformat()}
        assert (
            client.post(reverse("hub_guild_event_skip_dates", args=[event.guild_id, event.pk]), data).status_code == 403
        )
        assert client.post(reverse("hub_event_skip_dates", args=[event.pk]), data).status_code == 403
        assert not CommunityEventSkip.objects.exists()

    def it_is_404_for_another_guilds_event_through_this_guilds_route(client: Client):
        user = _user("lead")
        own = GuildFactory(guild_lead=user.member)
        other = _weekly()
        client.login(username="lead", password="pass")
        url = reverse("hub_guild_event_skip_dates", args=[own.pk, other.pk])
        assert client.post(url, {"action": "skip", "first": _first_date(other).isoformat()}).status_code == 404

    def it_is_403_through_the_guild_route_when_the_event_refuses_the_editor(client: Client):
        user = _user("lead")
        guild = GuildFactory(guild_lead=user.member)
        event = _weekly(guild=guild)
        client.login(username="lead", password="pass")
        url = reverse("hub_guild_event_skip_dates", args=[guild.pk, event.pk])
        with patch("hub.views.can_edit_event", return_value=False):
            assert client.post(url, {"action": "skip", "first": _first_date(event).isoformat()}).status_code == 403

    def it_lets_a_calendar_administrator_skip_from_the_calendar(client: Client):
        user = _user("calendar")
        user.member.admin_capabilities.create(capability=AdminCapability.Capability.EVENTS_APPROVER)
        event = _weekly()
        client.login(username="calendar", password="pass")
        resp = client.post(
            reverse("hub_event_skip_dates", args=[event.pk]),
            {"action": "skip", "first": _first_date(event).isoformat()},
        )
        assert resp["Location"] == reverse("hub_event_edit", args=[event.pk])
        assert CommunityEventSkip.objects.filter(event=event).count() == 1

    def it_takes_posts_only(client: Client):
        event, _composer, skip_url = _lead_with_series(client)
        assert client.get(skip_url).status_code == 405
